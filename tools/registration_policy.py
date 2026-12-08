"""Static policy for automatic registration of small numerical builder plans."""
from __future__ import annotations

import ast
import re
from pathlib import Path, PureWindowsPath


POLICY = "numerical-plan-v1"
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
_MATH = set("sqrt hypot sin cos tan asin acos atan atan2 radians degrees log log10 exp fabs floor ceil".split())
_BUILTINS = {"abs", "float", "min", "max", "round"}
_CONSTANTS = {"pi", "e", "tau"}
_TYPES = {"float", "int", "bool", "str", "dict", "list", "tuple"}
_RUNTIME = {"project", "port", "outdir"}
_MAX_PLAN_BYTES = 32_768
_MAX_AST_DEPTH = 64
_MAX_EXPRESSION_COST = 1000


class ManualReview(ValueError):
    """The request needs an operator because a policy condition was not met."""


def registration_scope(builders, request):
    builder_id = request["builder_id"]
    if not isinstance(builder_id, str) or not _ID.fullmatch(builder_id) or PureWindowsPath(builder_id).is_reserved():
        raise ManualReview("Builder 名称不能用于安全的本地文件名")
    if any(key.casefold() == builder_id.casefold() for key in builders):
        raise ManualReview("此 Builder 名称已注册，请提交版本更新")
    if request.get("old_approved_sha256") != "":
        raise ManualReview("首次注册请求含有旧版本摘要")
    meta = request.get("new_builder")
    if (not isinstance(meta, dict) or set(meta) - {"entrypoint", "output_roots", "targets"}
            or meta.get("entrypoint") != "run"):
        raise ManualReview("首次注册仅支持已知的注册字段和 run 入口")
    requested = _roots(meta.get("output_roots"))
    targets = meta.get("targets", [])
    if not isinstance(targets, list):
        raise ManualReview("项目和设计的授权范围格式有误")
    requested_targets = [_target(row) for row in targets]
    # One previously operator-authorized builder must cover the complete scope.
    for key, entry in builders.items():
        if not isinstance(entry, dict) or entry.get("auto_registration_policy"):
            continue
        try:
            allowed = _roots(entry.get("output_roots"), trusted=True)
            if not all(any(path.is_relative_to(parent) for parent in allowed) for path in requested):
                continue
            if "targets" in entry:
                baseline = [_target(row) for row in entry["targets"]]
                if not requested_targets or not all(
                    any((p, d) == (path, design) and (not sha or sha == digest)
                        for p, d, sha in baseline) for path, design, digest in requested_targets
                ):
                    continue
            return key, entry
        except (TypeError, ValueError, OSError, RuntimeError):
            continue
    raise ManualReview("输出目录或项目目标超出已有人工授权范围")


def _roots(roots, *, trusted=False):
    if not isinstance(roots, list) or not roots:
        raise ManualReview("缺少绝对输出目录")
    resolved = []
    for item in roots:
        if not isinstance(item, str) or not Path(item).is_absolute():
            raise ManualReview("输出目录必须是绝对路径")
        path = Path(item).resolve()
        if path.parent == path or (not trusted and Path(item) != path):
            raise ManualReview("输出目录必须是明确的项目目录")
        resolved.append(path)
    return resolved


def _target(row):
    if (not isinstance(row, dict) or set(row) - {"project_path", "design", "project_sha256"}
            or not isinstance(row.get("design"), str) or not row["design"].strip()
            or not isinstance(row.get("project_path"), str)):
        raise ManualReview("项目和设计的授权范围格式有误")
    path = Path(row["project_path"])
    digest = row.get("project_sha256")
    if not path.is_absolute() or path.suffix.lower() != ".aedt" or (
        digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest))
    ):
        raise ManualReview("项目授权需要绝对 AEDT 路径和有效的摘要")
    return path.resolve(), row["design"], digest.lower() if digest else None


def _literal(node):
    return (isinstance(node, ast.Constant) and type(node.value) in (int, float, bool, str, type(None))
            or isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub))
            and isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float))


def _at(node, message):
    line = getattr(node, "lineno", None)
    return ManualReview("第 %d 行：%s" % (line, message) if line is not None else message)


def _call_label(function):
    parts = []
    while isinstance(function, ast.Attribute):
        parts.append(function.attr)
        function = function.value
    parts.append(function.id if isinstance(function, ast.Name) else type(function).__name__)
    return ".".join(reversed(parts))[:160]


def _aedt_project_actions(tree):
    """Find concrete operations to show when a numerical plan is rejected."""
    nodes = list(ast.walk(tree))
    modules = [node.module or "" for node in nodes if isinstance(node, ast.ImportFrom)]
    modules.extend(alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names)
    if not any(name == root or name.startswith(root + ".")
               for name in modules for root in ("ansys.aedt", "pyaedt")):
        return []

    saves = {"save_project", "SaveAs"}
    edits = {"create_box", "create_cylinder", "create_polyline", "create_setup",
             "assign_perfect_e", "assign_radiation_boundary_to_faces"}
    first = {}
    for call in nodes:
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        method = call.func.attr
        if method in saves:
            label = "保存 AEDT 工程"
        elif method in edits:
            label = "修改 AEDT 模型"
        else:
            continue
        item = (call.lineno, _call_label(call.func))
        if label not in first or item < first[label]:
            first[label] = item
    findings = sorted(first.items(), key=lambda row: row[1])
    return [f"第 {line} 行 {label}（{call}）" for label, (line, call) in findings]


class PlanChecker:
    """Check a small positive grammar. No candidate names are looked up or called."""
    def __init__(self, params):
        self.params = params
        self.math = False
        self.imported = set()
        self.kwargs = None

    def check(self, source):
        if len(source) > _MAX_PLAN_BYTES:
            raise ManualReview("候选文件超过 32 KiB，请人工审查")
        tree = ast.parse(source)
        # Width alone does not make an operation risky. Bound depth before the
        # recursive check, then let the grammar classify every operation.
        stack = [(tree, 0)]
        while stack:
            node, depth = stack.pop()
            if depth > _MAX_AST_DEPTH:
                raise _at(node, "语法嵌套超过 %d 层，请将表达式拆成独立的中间变量" % _MAX_AST_DEPTH)
            stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
        try:
            self._check_module(tree)
        except ManualReview as exc:
            actions = _aedt_project_actions(tree)
            if actions:
                raise ManualReview("脚本包含 AEDT 工程操作：" + "；".join(actions) + "。此类操作首次登记需人工审批") from exc
            raise

    def _check_module(self, tree):
        env = {}
        run = None
        for stmt in tree.body:
            if self._docstring(stmt):
                continue
            if isinstance(stmt, ast.FunctionDef) and stmt.name == "run" and run is None:
                run = stmt
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name != "math" or alias.asname:
                        raise _at(stmt, "数值方案暂不支持导入 %s" % alias.name)
                    self.math = True
            elif isinstance(stmt, ast.ImportFrom):
                names = {a.name for a in stmt.names}
                if stmt.level or any(a.asname for a in stmt.names):
                    module = "." * stmt.level + (stmt.module or "")
                    raise _at(stmt, "依赖 %s（%s）需要人工审查。自动注册仅支持绝对导入且不使用别名"
                              % (module, "、".join(sorted(names))))
                if stmt.module == "__future__" and names == {"annotations"}:
                    continue
                if stmt.module != "math" or not names <= _MATH | _CONSTANTS:
                    raise _at(stmt, "数值方案暂不支持从 %s 导入 %s" % (stmt.module, "、".join(sorted(names))))
                self.imported.update(names)
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and _literal(stmt.value):
                self._bind(stmt.targets[0], self._expr(stmt.value, env), env)
            else:
                if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                    operation = "调用 %s()" % _call_label(stmt.value.func)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    operation = "函数 %s()" % stmt.name
                elif isinstance(stmt, ast.ClassDef):
                    operation = "类 %s" % stmt.name
                else:
                    operation = type(stmt).__name__
                raise _at(stmt, "模块级操作 %s 需要人工审查。模块仅可声明常量、导入已核准的数学函数并定义 run"
                          % operation)
        if run is None or run.decorator_list or run.args.vararg or run.args.posonlyargs or getattr(run, "type_params", []):
            raise _at(run, "必须提供普通的 run 入口，支持守卫传入的关键字参数")
        args = run.args.args + run.args.kwonlyargs
        self.kwargs = run.args.kwarg.arg if run.args.kwarg else None
        names = {arg.arg for arg in args}
        if not self.kwargs and not _RUNTIME <= names:
            raise _at(run, "run 需要接收 port、project、outdir 或 **kwargs")
        if names - _RUNTIME - set(self.params) or (set(self.params) - names and not self.kwargs):
            raise _at(run, "run 的参数与申报的参数表不一致")
        annotations = [run.returns] + [a.annotation for a in args]
        if run.args.kwarg:
            annotations.append(run.args.kwarg.annotation)
        for annotation in annotations:
            if annotation is not None and not (isinstance(annotation, ast.Name) and annotation.id in _TYPES):
                raise _at(annotation, "这类类型注解需要人工审查。请使用 float、int 等简单注解")
        defaults = ([None] * (len(run.args.args) - len(run.args.defaults)) + run.args.defaults
                    + run.args.kw_defaults)
        for arg, default in zip(args, defaults):
            if default is not None and not _literal(default):
                raise _at(default, "run 的默认参数仅可使用简单常量")
            numeric = self.params.get(arg.arg, {}).get("type") == "number" or arg.arg == "port"
            if default is not None and not self._expr(default, env)[0]:
                numeric = False
            self._bind(ast.copy_location(ast.Name(id=arg.arg), arg), (numeric, 1), env)
        if self.kwargs:
            self._bind(ast.copy_location(ast.Name(id=self.kwargs), run.args.kwarg), (False, 1), env)
        self._statements(run.body, env)
        if not any(isinstance(n, ast.Return) for n in ast.walk(run)):
            raise _at(run, "run 需要返回模型数据")

    @staticmethod
    def _docstring(stmt):
        return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)

    def _bind(self, target, value, env):
        if (not isinstance(target, ast.Name) or target.id.startswith("__") or target.id in env
                or target.id in _MATH | _BUILTINS | _CONSTANTS | _TYPES | {"math", "run"}):
            raise _at(target, "变量名重用或赋值目标需要人工审查，请使用新的局部变量")
        env[target.id] = value

    def _statements(self, statements, env):
        for stmt in statements:
            if self._docstring(stmt):
                continue
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                self._bind(stmt.targets[0], self._expr(stmt.value, env), env)
            elif isinstance(stmt, ast.Return):
                self._expr(stmt.value, env)
            elif isinstance(stmt, ast.If):
                self._expr(stmt.test, env)
                self._statements(stmt.body, env.copy())
                self._statements(stmt.orelse, env.copy())
            else:
                if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                    raise _at(stmt, "独立调用 %s() 需要人工审查。数值方案仅可使用计算结果" %
                              _call_label(stmt.value.func))
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    names = ", ".join(alias.name for alias in stmt.names)
                    module = "%s 中的 " % stmt.module if isinstance(stmt, ast.ImportFrom) and stmt.module else ""
                    raise _at(stmt, "run 内的导入（%s%s）需要人工审查，请在模块顶部导入已核准的数学函数" %
                              (module, names))
                raise _at(stmt, "语句 %s 需要人工审查。数值方案的 run 仅可赋值、条件判断或返回数据" %
                          type(stmt).__name__)

    def _expr(self, node, env):
        # Track expression expansion as well as numeric types. This also limits
        # growth when repeated local references form a large implicit result.
        numeric = False
        children = []
        factor = 1
        if isinstance(node, ast.Constant) and _literal(node):
            if type(node.value) is int and node.value.bit_length() > 64:
                raise _at(node, "整数常量超过 64 位，请人工审查")
            return type(node.value) in (int, float), 1
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in self.imported & _CONSTANTS:
                return True, 1
            raise _at(node, "未授权的名称 %s，请使用已申报的参数或局部变量" % node.id)
        if isinstance(node, ast.Attribute) and self._math_member(node) in _CONSTANTS:
            return True, 1
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
            value = self._expr(node.operand, env)
            if isinstance(node.op, ast.Not):
                return False, value[1]
            if value[0]:
                return value
            raise _at(node, "仅支持对数值执行算术运算")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
            if isinstance(node.op, ast.Pow):
                if not isinstance(node.right, ast.Constant) or type(node.right.value) is not int or not 0 <= node.right.value <= 4:
                    raise _at(node, "仅支持 0 至 4 的常量指数")
                factor = max(1, node.right.value)
            numeric = True
            children = [node.left, node.right]
        elif isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else self._math_member(node.func)
            permitted = (_BUILTINS | self.imported & _MATH) if isinstance(node.func, ast.Name) else _MATH
            if not name or name not in permitted or node.keywords:
                raise _at(node, "调用 %s() 需要人工审查，仅支持已核准的数值函数和位置参数" %
                          _call_label(node.func))
            if not node.args:
                raise _at(node, "数值函数 %s() 需要参数" % name)
            numeric = True
            children = node.args
        elif isinstance(node, (ast.List, ast.Tuple)):
            children = node.elts
        elif isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in node.keys):
            children = node.values
        elif isinstance(node, ast.Compare) and all(isinstance(op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in node.ops):
            children = [node.left, *node.comparators]
        elif isinstance(node, ast.IfExp):
            test = self._expr(node.test, env)
            yes = self._expr(node.body, env)
            no = self._expr(node.orelse, env)
            return yes[0] and no[0], self._cost(test[1] + yes[1] + no[1], node)
        elif (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == self.kwargs and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str) and node.slice.value in set(self.params) | _RUNTIME):
            name = node.slice.value
            return self.params.get(name, {}).get("type") == "number" or name == "port", 1
        else:
            raise _at(node, "表达式 %s 需要人工审查，请将逻辑改为支持的数值表达式" % type(node).__name__)
        values = [self._expr(child, env) for child in children]
        if numeric and not all(value[0] for value in values):
            raise _at(node, "仅支持对已声明的数值执行数学运算")
        return numeric, self._cost(1 + factor * sum(cost for _, cost in values), node)

    @staticmethod
    def _cost(amount, node):
        if amount > _MAX_EXPRESSION_COST:
            raise _at(node, "表达式展开成本超过 %d，请减少重复引用或缩减输出数据" % _MAX_EXPRESSION_COST)
        return amount

    def _math_member(self, node):
        if self.math and isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "math":
            return node.attr
        return None
