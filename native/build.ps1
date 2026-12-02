#Requires -Version 7
[CmdletBinding()]
param([string]$CaxaRoot, [string]$MsBuildPath, [switch]$CheckOnly)
$ErrorActionPreference='Stop'
if (!$CaxaRoot) {
    $CaxaRoot = if ($env:CAXA_PATH) { Split-Path (Split-Path $env:CAXA_PATH -Parent) -Parent } else { Join-Path $env:ProgramFiles 'CAXA/CAXA CAD/2020' }
}
$sdk=Join-Path $CaxaRoot 'CRX'
foreach ($item in 'Inc/crxEntryPoint.h','Inc/dbents.h','Lib/CrxDb.lib','ObjectCRX_Samples/Chapter01_HelloWorld/Hello1/Hello1100.vcxproj','ObjectCRX_Samples/Chapter01_HelloWorld/Hello1/Hello1.cpp','ObjectCRX_Samples/Chapter01_HelloWorld/Hello1/StdAfx.h') {
    if (!(Test-Path -LiteralPath (Join-Path $sdk $item) -PathType Leaf)) {throw "CAXA SDK prerequisite not found: $item"}
}
Write-Host 'CAXA SDK and official VC10 example: found.'
if (!$MsBuildPath) {
    # The VS2010 sample uses MSBuild ToolsVersion 4.0; the .NET copy can exist without C++ targets.
    $MsBuildPath=Join-Path $env:windir 'Microsoft.NET/Framework/v4.0.30319/MSBuild.exe'
    if (!(Test-Path -LiteralPath $MsBuildPath -PathType Leaf)) {
        $MsBuildPath=(Get-Command MSBuild.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }
}
if (!$MsBuildPath -or !(Test-Path -LiteralPath $MsBuildPath -PathType Leaf)) {
    Write-Error 'MSBuild not found. This probe needs VC10 x64 C++, MFC 10 development files and a compatible Windows SDK. Nothing was installed.' -ErrorAction Continue
    exit 2
}
Write-Host "MSBuild: $MsBuildPath"
$argsList=@((Join-Path $PSScriptRoot 'NativeProbe.vcxproj'),'/nologo','/v:minimal','/p:Configuration=Release','/p:Platform=x64',"/p:CaxaCrxSdk=$sdk")
$argsList+= if ($CheckOnly) {'/t:ProbeToolchain'} else {'/t:Build'}
& $MsBuildPath @argsList
$rc=$LASTEXITCODE
if ($CheckOnly -and $rc) {
    Write-Error 'C++ preflight failed. MSBuild alone or a runtime-only package is insufficient; see the first build error above. Nothing was installed.' -ErrorAction Continue
    exit 2
}
exit $rc
