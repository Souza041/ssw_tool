[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$BuildLabel = "",
    [string]$Python = "py",
    [string]$Iscc = ""
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$buildVenv = Join-Path $root "build\agent-venv"
$browserRoot = Join-Path $root "build\playwright-browsers"
$pythonExe = Join-Path $buildVenv "Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
    if ($Python -eq "py") {
        & $Python -3 -m venv $buildVenv
    } else {
        & $Python -m venv $buildVenv
    }
    if ($LASTEXITCODE -ne 0) { throw "Não foi possível criar o ambiente de build." }
}
$protocolVersion = & $pythonExe -c "import runpy,sys; print(runpy.run_path(sys.argv[1])['INDIVIDUAL_AGENT_VERSION'])" (Join-Path $root "modules\local_agent\config.py")
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($protocolVersion)) {
    throw "Não foi possível ler a versão do agente."
}
if ($Version -and $Version -ne $protocolVersion) {
    throw "A versão do instalador deve corresponder à versão anunciada pelo agente ($protocolVersion)."
}
$Version = $protocolVersion
if (-not $BuildLabel) { $BuildLabel = $Version }
if ($BuildLabel -notmatch '^[A-Za-z0-9._-]+$') { throw "BuildLabel inválido." }
if (Test-Path (Join-Path $root "dist\installer\$BuildLabel\NexusAgentSetup-$Version.exe")) {
    throw "O instalador $BuildLabel já existe e não será sobrescrito."
}
& $pythonExe -m pip install --disable-pip-version-check -r (Join-Path $root "requirements.txt") -r (Join-Path $root "requirements-agent.txt")
if ($LASTEXITCODE -ne 0) { throw "Falha ao instalar as dependências do build." }
$env:PLAYWRIGHT_BROWSERS_PATH = $browserRoot
& $pythonExe -m playwright install chromium
if ($LASTEXITCODE -ne 0) { throw "Falha ao preparar o Chromium do build." }
& $pythonExe -m PyInstaller --clean --noconfirm (Join-Path $root "deploy\local_agent\NexusAgent.spec") --distpath (Join-Path $root "dist") --workpath (Join-Path $root "build\pyinstaller")
if ($LASTEXITCODE -ne 0) { throw "Falha no PyInstaller." }
$agentExe = Join-Path $root "dist\NexusAgent\NexusAgent.exe"
if (-not (Test-Path $agentExe)) { throw "PyInstaller não gerou NexusAgent.exe." }
if ([string]::IsNullOrWhiteSpace($Iscc)) {
    $command = Get-Command ISCC.exe -ErrorAction SilentlyContinue

    if ($command) {
        $Iscc = $command.Source
    } else {
        $candidates = @(
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
        )

        $Iscc = $candidates |
            Where-Object { Test-Path $_ } |
            Select-Object -First 1
    }
}
if ([string]::IsNullOrWhiteSpace($Iscc) -or -not (Test-Path $Iscc)) {
    throw "Inno Setup 6 (ISCC.exe) não encontrado. O NexusAgent.exe foi gerado; instale o Inno Setup e execute novamente."
}
& $Iscc "/DMyAppVersion=$Version" "/DOutputLabel=$BuildLabel" "/DSourceRoot=$root" (Join-Path $root "deploy\local_agent\NexusAgentSetup.iss")
if ($LASTEXITCODE -ne 0) { throw "Falha no Inno Setup." }
$installer = Join-Path $root "dist\installer\$BuildLabel\NexusAgentSetup-$Version.exe"
if (-not (Test-Path $installer)) { throw "Inno Setup não gerou NexusAgentSetup.exe." }
Get-FileHash -Algorithm SHA256 $agentExe, $installer | ForEach-Object {
    "{0}  {1}" -f $_.Hash.ToLowerInvariant(), (Split-Path $_.Path -Leaf)
} | Set-Content -Encoding ascii (Join-Path $root "dist\installer\$BuildLabel\SHA256SUMS.txt")
Write-Host "OK: artefatos reproduzíveis em dist\installer. Nenhum segredo foi incorporado."
