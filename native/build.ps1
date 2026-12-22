#Requires -Version 7
[CmdletBinding()]
param([string]$CaxaRoot, [string]$MsBuildPath, [switch]$CheckOnly, [switch]$Candidate)
$ErrorActionPreference = 'Stop'
if (!$CaxaRoot) {
    if ($env:CAXA_PATH) {
        $CaxaRoot = Split-Path (Split-Path $env:CAXA_PATH -Parent) -Parent
    } else {
        $CaxaRoot = (Get-ItemProperty 'HKLM:\Software\CAXA\CAXA CAD\27.0' -Name InstallDir -ErrorAction SilentlyContinue).InstallDir
        if (!$CaxaRoot) { $CaxaRoot = Join-Path $env:ProgramFiles 'CAXA/CAXA CAD/2027' }
    }
}
$sdk = Join-Path $CaxaRoot 'CRX'
$example = 'ObjectCRX_Samples/Chapter01_HelloWorld/Hello1'
foreach ($item in 'Inc/crxEntryPoint.h', 'Inc/dbents.h', 'Lib/CrxDb.lib', "$example/Hello1.vcxproj", "$example/Hello1.cpp", "$example/StdAfx.h") {
    if (!(Test-Path -LiteralPath (Join-Path $sdk $item) -PathType Leaf)) { throw "CAXA 2027 x64 SDK prerequisite not found: $item" }
}
if (!(Select-String -LiteralPath (Join-Path $sdk "$example/Hello1.vcxproj") -SimpleMatch 'CRX_PATH_2027_x64' -Quiet)) {
    throw 'Expected the CAXA 2027 x64 SDK. Other SDK versions are not supported.'
}
$sdk = (Resolve-Path -LiteralPath $sdk).Path
Write-Host 'CAXA 2027 x64 SDK and official Hello1 example: found.'

if (!$MsBuildPath) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $MsBuildPath = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.14.29.16.11.x86.x64 -find 'MSBuild\Current\Bin\MSBuild.exe' | Select-Object -First 1
        if (!$MsBuildPath) {
            $MsBuildPath = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -find 'MSBuild\Current\Bin\MSBuild.exe' | Select-Object -First 1
        }
    }
    if (!$MsBuildPath) {
        $MsBuildPath = (Get-Command MSBuild.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }
}
if (!$MsBuildPath -or !(Test-Path -LiteralPath $MsBuildPath -PathType Leaf)) {
    Write-Error 'Visual Studio MSBuild not found. Install MSVC v142 x64, MFC for v142 and a Windows 10 SDK on the build machine.' -ErrorAction Continue
    exit 2
}
Write-Host "MSBuild: $MsBuildPath"
$argsList = @((Join-Path $PSScriptRoot 'NativeProbe.vcxproj'), '/nologo', '/v:minimal', '/p:Configuration=Release', '/p:Platform=x64', "/p:CaxaCrxSdk=$sdk")
if ($Candidate) {
    $out = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../build/native-2027-candidate'))
    $argsList += @("/p:OutDir=$out/", "/p:IntDir=$out/obj/")
}
$argsList += if ($CheckOnly) { '/t:ProbeToolchain' } else { '/t:Build' }
& $MsBuildPath @argsList
$rc = $LASTEXITCODE
if ($CheckOnly -and $rc) {
    Write-Error 'C++ preflight failed. Check the first MSBuild error above; runtime DLLs are not development components.' -ErrorAction Continue
    exit 2
}
exit $rc
