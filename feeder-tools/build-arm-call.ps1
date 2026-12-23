$ErrorActionPreference = 'Stop'
$llvm = $env:LLVM_BIN
if (-not $llvm) { $llvm = 'C:\Program Files\LLVM\bin' }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$clang = Join-Path $llvm 'clang.exe'
$objdump = Join-Path $llvm 'llvm-objdump.exe'
$readelf = Join-Path $llvm 'llvm-readelf.exe'
$argsList = @(
  '--target=armv7a-linux-gnueabihf', '-marm', '-O2', '-nostdlib', '-ffreestanding',
  '-fno-stack-protector', '-fno-builtin', '-fno-pic', '-fno-pie', '-no-pie', '-static',
  '-Wl,-Ttext=0x10000', '-Wl,-e,_start', '-Wl,--build-id=none', '-Wl,-z,notext',
  '-fuse-ld=lld', '-o', 'arm_call.exe', 'arm_call.c'
)
& $clang @argsList
if ($LASTEXITCODE -ne 0) { throw "clang failed: $LASTEXITCODE" }
& $readelf -h arm_call.exe | Select-Object -First 16
& $objdump -d arm_call.exe | Select-Object -First 24
