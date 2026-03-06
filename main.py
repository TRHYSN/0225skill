"""main.py — 异步入口，展示 Gateway 生命周期"""
import asyncio, logging
from dotenv import load_dotenv
from config import SkillConfig, TaskType
from gateway import Gateway, StreamInterruptedError
from persistence import StateDB

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)


async def main():
    load_dotenv()
    config = SkillConfig.from_yaml("config.yaml")

    # 启动时校验所有已启用模型的凭据
    errors = config.validate_all()
    if errors:
        for e in errors:
            print(f"⚠ 配置警告: {e}")

    # ★ 依赖注入: Gateway 持有 config + db
    db = StateDB(config.db_path)
    gw = Gateway(config, db)
    await gw.start()

    try:
        payload = {
            "messages": [{"role": "user", "content": "Hello, please say hi back!"}],
        }

        # F1: 按任务类型路由（traverse → gpt-4o-mini）
        print("─" * 60)
        print("Dispatching with task_type=traverse ...")
        print("─" * 60)
        try:
            async for chunk in gw.dispatch(payload, TaskType.TRAVERSE):
                print(chunk, end="", flush=True)
            print("\n✅ Done")
        except StreamInterruptedError as e:
            # 流中途断开 — 调用方决定是否发起全新完整重试
            print(f"\n⚠ 流中断: {e}")
        except RuntimeError as e:
            print(f"\n❌ 所有模型失败: {e}")

    finally:
        await gw.close()


if __name__ == "__main__":
    asyncio.run(main())
