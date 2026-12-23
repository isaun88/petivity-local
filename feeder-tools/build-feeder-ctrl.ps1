$ErrorActionPreference = 'Stop'
$llvm = $env:LLVM_BIN
if (-not $llvm) { $llvm = 'C:\Program Files\LLVM\bin' }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$clang = Join-Path $llvm 'clang.exe'
$readelf = Join-Path $llvm 'llvm-readelf.exe'
$argsList = @(
  '--target=armv7a-linux-gnueabihf', '-marm', '-O2', '-fPIC', '-shared', '-nostdlib',
  '-ffreestanding', '-fno-stack-protector', '-fno-builtin',
  '-fno-asynchronous-unwind-tables', '-fno-unwind-tables',
  '-Wl,-soname,libfeeder_ctrl.so', '-Wl,--build-id=none',
  '-Wl,--allow-shlib-undefined', '-fuse-ld=lld',
  '-o', 'libfeeder_ctrl.so', 'libfeeder_ctrl.c'
)
& $clang @argsList
if ($LASTEXITCODE -ne 0) { throw "clang failed: $LASTEXITCODE" }
& $readelf -h libfeeder_ctrl.so | Select-Object -First 18
& $readelf -d libfeeder_ctrl.so | Select-String -Pattern 'INIT|NEEDED|SONAME|REL|TEXTREL'
& $readelf --dyn-syms libfeeder_ctrl.so | Select-String -Pattern 'pthread_create|UND'

# tiny preload test library (used once to verify uClibc LD_PRELOAD + pthread_create)
$argsList2 = @(
  '--target=armv7a-linux-gnueabihf', '-marm', '-O2', '-fPIC', '-shared', '-nostdlib',
  '-ffreestanding', '-fno-stack-protector', '-fno-builtin',
  '-fno-asynchronous-unwind-tables', '-fno-unwind-tables',
  '-Wl,--build-id=none', '-Wl,--allow-shlib-undefined', '-fuse-ld=lld',
  '-o', 'libpreload_test.so', 'preload_test.c'
)
& $clang @argsList2
if ($LASTEXITCODE -ne 0) { throw "clang (test) failed: $LASTEXITCODE" }
