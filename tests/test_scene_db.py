"""場景表的持久化與 CAS 併發語意（純 DB，不碰 Telegram）。"""

import asyncio
import os

from app.database import Database

DB = "/tmp/sdf_test/scene_test.db"


def _fresh_db_path() -> str:
    os.makedirs("/tmp/sdf_test", exist_ok=True)
    if os.path.exists(DB):
        os.remove(DB)
    return DB


def test_open_scene_is_parallel_per_target():
    path = _fresh_db_path()

    async def main():
        db = Database(path)
        await db.connect()
        try:
            a = await db.open_scene(111, 900, "浴室")
            assert a and a["stage"] == "warm"
            # 同群同一目標再開：回既有那場，不覆蓋、goal 不換
            again = await db.open_scene(111, 900, "沙發")
            assert again["id"] == a["id"]
            assert again["goal"] == "浴室"
            # 同群不同目標＝獨立的一場（多目標並行）
            b = await db.open_scene(111, 902, "車上")
            assert b["id"] != a["id"]
            assert await db.get_open_scene(111, 900) is not None
            assert await db.get_open_scene(111, 902) is not None
            # 不指定目標時回「最近推進」的那場（群級 lookup 回退）
            latest = await db.get_open_scene(111)
            assert latest["target_member_id"] in (900, 902)
            # 另一個群是獨立的
            other = await db.open_scene(222, 900, "車上")
            assert other["id"] != a["id"]
        finally:
            await db.close()

    asyncio.run(main())


def test_parallel_scenes_are_capped():
    path = _fresh_db_path()

    async def main():
        db = Database(path)
        await db.connect()
        try:
            from app import database

            cap = database._MAX_PARALLEL_SCENES
            # 上限必須永遠 ≥1（SCENE_MAX_PARALLEL=0 不得變成無限並行）
            assert cap >= 1
            for t in range(cap):
                s = await db.open_scene(321, 9000 + t, "浴室")
                assert s is not None
            # 超過並行上限：不再為新目標開場（回 None），避免萬人群場爆炸
            assert await db.open_scene(321, 9999, "車上") is None
        finally:
            await db.close()

    asyncio.run(main())


def test_max_parallel_clamps_zero_and_negative():
    # 回滾語意：SCENE_MAX_PARALLEL=0/-5 不能解開封頂（舊版 0=單場，新索引下 0=無限）
    from app.database import _scene_max_parallel

    for bad in ("0", "-5", "abc", ""):
        os.environ["SCENE_MAX_PARALLEL"] = bad
        assert _scene_max_parallel() >= 1
    os.environ["SCENE_MAX_PARALLEL"] = "9999"
    assert _scene_max_parallel() == 32
    os.environ.pop("SCENE_MAX_PARALLEL", None)



def test_transition_cas_only_first_wins():
    path = _fresh_db_path()

    async def main():
        db = Database(path)
        await db.connect()
        try:
            scene = await db.open_scene(333, 900, "浴室")
            sid = scene["id"]
            # 兩個 worker 同時想從 warm 推進：只有一個成功
            results = await asyncio.gather(
                db.transition_scene(sid, "warm", "build", "a"),
                db.transition_scene(sid, "warm", "build", "b"),
            )
            assert sorted(results) == [False, True]
            row = await db.get_open_scene(333)
            assert row["stage"] == "build"
        finally:
            await db.close()

    asyncio.run(main())


def test_close_releases_the_slot_and_sets_cooldown():
    path = _fresh_db_path()

    async def main():
        db = Database(path)
        await db.connect()
        try:
            scene = await db.open_scene(444, 900, "浴室")
            sid = scene["id"]
            assert await db.transition_scene(sid, "warm", "closed", "done")
            assert await db.get_open_scene(444) is None
            # 關場後冷卻時間內不再開新場（由呼叫方判斷）
            assert await db.scene_cooldown_left(444, 1800) > 1700
            # 同一群可以再開一場新的
            new = await db.open_scene(444, 901, "沙發")
            assert new["id"] != sid
        finally:
            await db.close()

    asyncio.run(main())


def test_expire_scenes_closes_stale_rows():
    path = _fresh_db_path()

    async def main():
        db = Database(path)
        await db.connect()
        try:
            scene = await db.open_scene(555, 900, "浴室")
            # 假裝是兩小時前開的
            import time

            await db._c.execute(
                "UPDATE group_scenes SET opened_at = ? WHERE id = ?",
                (time.time() - 7200, scene["id"]),
            )
            await db._commit()
            assert await db.expire_scenes(1800) == 1
            assert await db.get_open_scene(555) is None
        finally:
            await db.close()

    asyncio.run(main())
