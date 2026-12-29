(module
  (type (;0;) (func (param i32) (result i32)))
  (import "env" "ext" (func (;0;) (type 0)))
  (global (;0;) (mut i32) i32.const 65536)
  (func (;1;) (type 0) (param i32) (result i32)
    local.get 0
    i32.const 1
    i32.add
  )
  (func (;2;) (type 0) (param i32) (result i32)
    local.get 0
    call 1
  )
  (func (;3;) (type 0) (param i32) (result i32)
    local.get 0
    call 0
  )
)
