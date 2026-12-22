$names = @(
    "DATABASE_URL",
    "CGPA_HUB_ALLOW_SQLITE",
    "APP_ENV",
    "AI_STUDIO_STORAGE_BACKEND"
)
$previous = @{}
foreach ($name in $names) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $pythonCommand = Get-Command py -ErrorAction SilentlyContinue
    if ($null -eq $pythonCommand) {
        throw "Python was not found. Install Python 3.12 or create the project .venv."
    }
    $python = $pythonCommand.Source
    $pythonArguments = @("-3.12", (Join-Path $PSScriptRoot "app.py"))
} else {
    $pythonArguments = @((Join-Path $PSScriptRoot "app.py"))
}

$env:DATABASE_URL = " "
$env:CGPA_HUB_ALLOW_SQLITE = "true"
$env:APP_ENV = "development"
$env:AI_STUDIO_STORAGE_BACKEND = "local"

Push-Location $PSScriptRoot
try {
    & $python @pythonArguments
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
    foreach ($name in $names) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], "Process")
    }
}

exit $exitCode
