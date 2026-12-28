#Requires -Version 7
param([Parameter(Mandatory)][string]$Destination,[Parameter(Mandatory)][string]$PythonArchive)
$ErrorActionPreference='Stop'
$root=(Resolve-Path -LiteralPath "$PSScriptRoot/..").Path
$out=[IO.Path]::GetFullPath($Destination,(Get-Location).Path)
$archive=(Resolve-Path -LiteralPath $PythonArchive).Path
if((Get-FileHash -LiteralPath $archive).Hash -ne '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'){throw 'Need python-3.14.11-embed-amd64.zip from python.org'}
if(Test-Path -LiteralPath $out){throw 'Choose a new directory'}
$crx=Join-Path $root 'build/native-2027-candidate/CaxaNativeControl.crx'
if(!([Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($crx))).Contains('"plugin_version":"1.6"')){throw 'Wrong CRX'}
$null=New-Item -ItemType Directory -Path $out
$runtime=Join-Path $out 'runtime'
Expand-Archive -LiteralPath $archive -DestinationPath $runtime
@('python314.zip','.','..','import site')|Set-Content -Encoding ascii -LiteralPath "$runtime/python314._pth"
& uv --no-config pip install --target "$runtime/Lib/site-packages" --python "$runtime/python.exe" --only-binary :all: --no-deps --link-mode copy -r "$root/requirements-desktop.txt"
if($LASTEXITCODE){throw 'Desktop requirements missing'}
$null=New-Item -ItemType Directory -Path "$out/crx","$out/caxa_mcp"
Copy-Item -LiteralPath $crx -Destination "$out/crx"
(Get-FileHash -LiteralPath $crx).Hash | Set-Content -LiteralPath "$out/crx/CaxaNativeControl.crx.sha256" -Encoding ascii
Copy-Item -LiteralPath "$PSScriptRoot/manage-crx.cmd","$PSScriptRoot/maintenance.md" -Destination $out
Get-ChildItem -LiteralPath "$root/caxa_mcp" -Filter '*.py' | Where-Object Name -notin 'cli.py','locator.py','server.py' | Copy-Item -Destination "$out/caxa_mcp"
foreach($f in 'desktop.py','run-desktop.cmd','LICENSE','requirements-desktop.txt'){Copy-Item -LiteralPath "$root/$f" -Destination $out}
Copy-Item -LiteralPath "$PSScriptRoot/desktop.md" -Destination "$out/使用说明.md"
& "$env:SystemRoot\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /target:winexe /platform:x64 /reference:System.Windows.Forms.dll "/out:$out\CAXA工程图纸助手.exe" "$PSScriptRoot\DesktopLauncher.cs"
if($LASTEXITCODE){throw 'Launcher compilation failed'}
& "$runtime/python.exe" -I -B -X utf8 -c 'import desktop,sys,importlib.util;from caxa_mcp import local_excel,plot_pdf;assert not importlib.util.find_spec("mcp");assert plot_pdf.runtime_status()["available"];print("Desktop runtime OK",sys.executable)'
if($LASTEXITCODE){throw 'Desktop self check failed'}
