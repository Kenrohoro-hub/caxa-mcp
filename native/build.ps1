#Requires -Version 7
[CmdletBinding()]
param([string]$CaxaRoot, [string]$MsBuildPath, [string]$WindowsSdkVersion, [switch]$CheckOnly)
$ErrorActionPreference='Stop'
if (!$CaxaRoot) {
    $CaxaRoot = if ($env:CAXA_PATH) { Split-Path (Split-Path $env:CAXA_PATH -Parent) -Parent } else { Join-Path $env:ProgramFiles 'CAXA/CAXA CAD/2020' }
}
$sdk=Join-Path $CaxaRoot 'CRX'
foreach ($item in @('Inc/crxEntryPoint.h','Inc/dbents.h','Lib/CrxDb.lib','ObjectCRX_Samples/Chapter01_HelloWorld/Hello1/Hello1.cpp','ObjectCRX_Samples/Chapter01_HelloWorld/Hello1/StdAfx.h')) {
    if (!(Test-Path -LiteralPath (Join-Path $sdk $item) -PathType Leaf)) {throw "CAXA SDK prerequisite not found: $item"}
}
Write-Host 'CAXA SDK and x64 host sample: found.'
if (!$MsBuildPath) {
    $finder=Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    if (Test-Path -LiteralPath $finder -PathType Leaf) {
        $MsBuildPath=@(& $finder -latest -products '*' -requires Microsoft.Component.MSBuild -find 'MSBuild\**\Bin\MSBuild.exe') | Select-Object -First 1
    }
    if (!$MsBuildPath) {$MsBuildPath=(Get-Command MSBuild.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source}
    if (!$MsBuildPath) {
        $legacy=Join-Path ${env:ProgramFiles(x86)} 'MSBuild/14.0/Bin/MSBuild.exe'
        if (Test-Path -LiteralPath $legacy -PathType Leaf) {$MsBuildPath=$legacy}
    }
}
if (!$MsBuildPath -or !(Test-Path -LiteralPath $MsBuildPath -PathType Leaf)) {
    Write-Error 'MSBuild not found. Build requires the MSVC v140 x64 toolset, matching MFC headers/libraries and a Windows SDK. Nothing was installed.' -ErrorAction Continue
    exit 2
}
$argsList=@((Join-Path $PSScriptRoot 'NativeProbe.vcxproj'), '/nologo', '/v:minimal', '/p:Configuration=Release','/p:Platform=x64', "/p:CaxaCrxSdk=$sdk")
if ($WindowsSdkVersion) {$argsList+="/p:WindowsTargetPlatformVersion=$WindowsSdkVersion"}
$argsList+= if ($CheckOnly) {'/t:ProbeToolchain'} else {'/t:Build'}
& $MsBuildPath @argsList
exit $LASTEXITCODE
