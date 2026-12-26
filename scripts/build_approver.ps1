# Build the standalone Windows GUI with PyInstaller 6, Pillow and psutil.
# Example: .\scripts\build_approver.ps1 -BuildPython .\.venv\Scripts\python.exe
[CmdletBinding()]
param(
    [string]$BuildPython = 'python',
    [string]$OutputDirectory = (Join-Path $PSScriptRoot '..\dist'),
    [string]$WorkDirectory = (Join-Path ([IO.Path]::GetTempPath()) 'aedt-builder-approver-build')
)

$ErrorActionPreference = 'Stop'
$python = (Get-Command -Name $BuildPython -CommandType Application | Select-Object -First 1).Source
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.FullName
$tools = Join-Path $root 'tools'
$assets = Join-Path $tools 'assets'
& $python -c "import sys; sys.path.insert(0, sys.argv[1]); from aedt_guard.resources import resource_status" $root
if ($LASTEXITCODE -ne 0) {
    throw 'The approver resource dashboard is unavailable. Install psutil in the build environment.'
}
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$work = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkDirectory)
[void][IO.Directory]::CreateDirectory($work)

$version = & $python (Join-Path $tools 'approver_version.py')
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+(\.\d+)?$') {
    throw 'Could not read the AEDT Builder Approver version.'
}
$versionParts = (@($version.Split('.')) + @('0', '0'))[0..3]
$fileVersion = $versionParts -join '.'
$versionTuple = $versionParts -join ', '
$versionResource = Join-Path $work 'approver-version.txt'
@"
VSVersionInfo(
    ffi=FixedFileInfo(filevers=($versionTuple), prodvers=($versionTuple), mask=0x3f,
                      flags=0, OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('FileDescription', 'AEDT Builder Approver'),
            StringStruct('ProductName', 'AEDT Builder Approver'),
            StringStruct('OriginalFilename', 'AEDT Builder Approver.exe'),
            StringStruct('FileVersion', '$fileVersion'),
            StringStruct('ProductVersion', '$version'),
        ])]),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)
"@ | Set-Content -LiteralPath $versionResource -Encoding UTF8

$arguments = @(
    '-m', 'PyInstaller', '--noconfirm', '--onefile', '--windowed',
    '--name', 'AEDT Builder Approver',
    '--paths', $root,
    '--paths', $tools,
    '--icon', (Join-Path $assets 'aedt_builder_approver.ico'),
    '--version-file', $versionResource,
    '--add-data', "${assets}:assets",
    '--specpath', $work,
    '--workpath', (Join-Path $work 'cache'),
    '--distpath', $output,
    (Join-Path $tools 'builder_approver_gui.py')
)
& $python @arguments
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}

$executable = Get-Item -LiteralPath (Join-Path $output 'AEDT Builder Approver.exe')
Write-Output $executable.FullName
