(module
  (func $bench_Runnable_0__get_Name (;0;) (type 4) (param i32 i32 i32) (result i32)
    local.get 0
    i32.const 16
    i32.sub
    local.set 0
    local.get 0
    i32.const 1
    i32.store offset=4 align=1
    global.get 1
    i32.load offset=8948 align=1
    i32.load align=1
  (func $bench_Runnable_0__Overhead (;1;) (type 2) (param i32 i32 i32)
    local.get 0
    i32.const 16
    i32.sub
    local.set 0
    local.get 0
    i32.const 1
    i32.store offset=4 align=1
  (func $"WasmClosedStaticRetBufThunk(Dviiii)" (;48;) (type 5) (param i32 i32 i32 i32)
    (local i32)
    local.get 3
    i32.const 4
    i32.sub
    i32.load
    local.set 4
    local.get 0
    local.get 2
    local.get 1
    local.get 4
    local.get 4
    i32.load
    call_indirect (type 5)
  (func $getWebcilSize (;49;) (type 12) (param i32)
    local.get 0
    i32.const 0
    i32.const 4
    memory.init 0
)
