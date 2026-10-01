import asyncio, sys
sys.path.insert(0, ".")
import server as s

async def show(title, coro):
    print(f"\n===== {title}"); print(await coro)

async def main():
    cpp = "examples/cpp/main.cpp"
    await show("bp", s.debug_breakpoint_set(file=cpp, line=14))
    await show("launch", s.debug_launch("examples/cpp/orders", timeout=10))
    await show("input", s.debug_send_input("bob"))
    await show("wait", s.debug_wait(10))
    await show("vars", s.debug_variables(depth=2))
    await show("eval", s.debug_evaluate("order.item_prices.size()"))
    await show("raw", s.debug_evaluate("info frame", raw_command=True))
    await show("cond", s.debug_breakpoint_set(file=cpp, line=14, condition="index == 2"))
    await show("continue", s.debug_continue(10))
    await show("step out", s.debug_step("out"))
    await show("stack", s.debug_stack())
    await show("list", s.debug_breakpoint_list())
    await show("remove", s.debug_breakpoint_remove(all=True))
    await show("continue", s.debug_continue(10))
    await show("term", s.debug_terminate())

    go = "examples/go/main.go"
    await show("go bp", s.debug_breakpoint_set(file=go, line=13, condition="index == 1"))
    await show("go launch", s.debug_launch("examples/go", timeout=60))
    await show("go vars", s.debug_variables(depth=2))
    await show("go eval", s.debug_evaluate("order.ItemPrices[index]"))
    await show("go step", s.debug_step("over", count=2))
    await show("go frame1", s.debug_variables(frame_index=1, depth=0))
    await show("go threads", s.debug_threads())
    await show("go raw", s.debug_evaluate("dlv help", raw_command=True))
    await s.debug_breakpoint_remove(all=True)
    await show("go continue", s.debug_continue(10))
    await show("go term", s.debug_terminate())

asyncio.run(main())
