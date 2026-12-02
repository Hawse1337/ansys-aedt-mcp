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


class PlanChecker:
    """Check a small positive grammar. No candidate names are looked up or called."""
    def __init__(self, params):
        self.params = params
        self.math = False
        self.imported = set()
        self.kwargs = None

    def check(self, source):
        if len(source) > 32_768:
            raise ManualReview("脚本较大，请人工审查首次注册")
        tree = ast.parse(source)
        if sum(1 for _ in ast.walk(tree)) > 600:
            raise ManualReview("脚本结构较复杂，请人工审查")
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
                        raise ManualReview("第 %d 行：依赖 %s 需要人工审查" % (stmt.lineno, alias.name))
                    self.math = True
            elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and all(not a.asname for a in stmt.names):
                names = {a.name for a in stmt.names}
                if stmt.module == "__future__" and names == {"annotations"}:
                    continue
                if stmt.module != "math" or not names <= _MATH | _CONSTANTS:
                    raise ManualReview("第 %d 行：依赖 %s（%s）需要人工审查" %
                                       (stmt.lineno, stmt.module, "、".join(sorted(names))))
                self.imported.update(names)
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and _literal(stmt.value):
                self._bind(stmt.targets[0], self._expr(stmt.value, env), env)
            else:
                raise ManualReview("模块仅可声明常量、导入已核准的数学函数并定义 run")
        if run is None or run.decorator_list or run.args.vararg or run.args.posonlyargs or getattr(run, "type_params", []):
            raise ManualReview("必须提供普通的 run 入口，支持守卫传入的关键字参数")
        args = run.args.args + run.args.kwonlyargs
        self.kwargs = run.args.kwarg.arg if run.args.kwarg else None
        names = {arg.arg for arg in args}
        if not self.kwargs and not _RUNTIME <= names:
            raise ManualReview("run 需要接收 port、project、outdir 或 **kwargs")
        if names - _RUNTIME - set(self.params) or (set(self.params) - names and not self.kwargs):
            raise ManualReview("run 的参数与申报的参数表不一致")
        annotations = [run.returns] + [a.annotation for a in args]
        if run.args.kwarg:
            annotations.append(run.args.kwarg.annotation)
        if any(a is not None and not (isinstance(a, ast.Name) and a.id in _TYPES) for a in annotations):
            raise ManualReview("复杂类型注解需要人工审查")
        defaults = ([None] * (len(run.args.args) - len(run.args.defaults)) + run.args.defaults
                    + run.args.kw_defaults)
        for arg, default in zip(args, defaults):
            if default is not None and not _literal(default):
                raise ManualReview("run 的默认参数仅可使用简单常量")
            numeric = self.params.get(arg.arg, {}).get("type") == "number" or arg.arg == "port"
            if default is not None and not self._expr(default, env)[0]:
                numeric = False
            self._bind(ast.Name(id=arg.arg), (numeric, 1), env)
        if self.kwargs:
            self._bind(ast.Name(id=self.kwargs), (False, 1), env)
        self._statements(run.body, env)
        if not any(isinstance(n, ast.Return) for n in ast.walk(run)):
            raise ManualReview("run 需要返回模型数据")

    @staticmethod
    def _docstring(stmt):
        return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)

    def _bind(self, target, value, env):
        if (not isinstance(target, ast.Name) or target.id.startswith("__") or target.id in env
                or target.id in _MATH | _BUILTINS | _CONSTANTS | _TYPES | {"math", "run"}):
            raise ManualReview("变量名重用或赋值目标需要人工审查")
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
                raise ManualReview("语句 %s 需要人工审查" % type(stmt).__name__)

    def _expr(self, node, env):
        # Track expression expansion as well as numeric types. This also limits
        # growth when repeated local references form a large implicit result.
        numeric = False
        children = []
        factor = 1
        if isinstance(node, ast.Constant) and _literal(node):
            if type(node.value) is int and node.value.bit_length() > 64:
                raise ManualReview("整数常量过大，请人工审查")
            return type(node.value) in (int, float), 1
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in self.imported & _CONSTANTS:
                return True, 1
            raise ManualReview("未授权的名称 %s" % node.id)
        if isinstance(node, ast.Attribute) and self._math_member(node) in _CONSTANTS:
            return True, 1
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
            value = self._expr(node.operand, env)
            if isinstance(node.op, ast.Not):
                return False, value[1]
            if value[0]:
                return value
            raise ManualReview("仅支持对数值执行算术运算")
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
            if isinstance(node.op, ast.Pow):
                if not isinstance(node.right, ast.Constant) or type(node.right.value) is not int or not 0 <= node.right.value <= 4:
                    raise ManualReview("仅支持 0 至 4 的常量指数")
                factor = max(1, node.right.value)
            numeric = True
            children = [node.left, node.right]
        elif isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else self._math_member(node.func)
            permitted = (_BUILTINS | self.imported & _MATH) if isinstance(node.func, ast.Name) else _MATH
            if not name or name not in permitted or node.keywords:
                raise ManualReview("函数调用需要人工审查，仅支持已核准的数值函数")
            if not node.args:
                raise ManualReview("数值函数需要参数")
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
            return yes[0] and no[0], self._cost(test[1] + yes[1] + no[1])
        elif (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == self.kwargs and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str) and node.slice.value in set(self.params) | _RUNTIME):
            name = node.slice.value
            return self.params.get(name, {}).get("type") == "number" or name == "port", 1
        else:
            raise ManualReview("表达式 %s 需要人工审查" % type(node).__name__)
        values = [self._expr(child, env) for child in children]
        if numeric and not all(value[0] for value in values):
            raise ManualReview("仅支持对已声明的数值执行数学运算")
        return numeric, self._cost(1 + factor * sum(cost for _, cost in values))

    @staticmethod
    def _cost(amount):
        if amount > 1000:
            raise ManualReview("表达式展开后过大，请人工审查")
        return amount

    def _math_member(self, node):
        if self.math and isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "math":
            return node.attr
        return None
