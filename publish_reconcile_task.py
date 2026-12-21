"""发布对账：启动快照有限轮只读对账 + 提交阶段网络异常差集兜底。"""

import asyncio

from loguru import logger


async def _sync_account_items(account_id: str, cookies_str: str) -> bool:
    """同步账号在售列表，返回是否成功。"""
    from XianyuAutoAsync import XianyuLive

    live = XianyuLive(cookies_str, account_id, register_instance=False)
    try:
        result = await live.get_all_items(sync_item_details=False)
        return bool(result.get('success'))
    finally:
        await live.close_session()


async def reconcile_publish_log_after_submit_network_error(
    log_id: int,
    account_id: str,
    cookies_str: str,
    title: str,
    before_ids,
):
    """提交商品发布阶段发生网络异常后，用「发布前后在售 item_id 差集」确认是否真的发布成功。

    只回填「唯一新增且标题匹配」的商品 item_id 为成功；否则返回 None（保留失败/待人工），
    避免把账号里原本就有的旧同名商品误判成这次发布成功。
    """
    from db_manager import db_manager

    try:
        ok = await _sync_account_items(account_id, cookies_str)
        if not ok:
            return None
        after_ids = db_manager.get_listed_item_ids(account_id)
        bound_ids = db_manager.get_bound_publish_item_ids(account_id)
        diff = (after_ids - set(before_ids or ())) - bound_ids
        if len(diff) != 1:
            return None
        new_item_id = next(iter(diff))
        new_title = db_manager.get_listed_item_title(account_id, new_item_id)
        if not new_title or new_title != str(title or '').strip():
            return None
        if log_id:
            db_manager.update_publish_log(
                log_id,
                status='success',
                item_id=new_item_id,
                item_url=f"https://www.goofish.com/item?id={new_item_id}",
                sync_status='success',
                sync_message='发布提交后网络异常，已按在售差集确认发布成功',
                error_message=None,
            )
        return new_item_id
    except Exception:
        return None


async def publish_reconcile_loop(snapshot, max_rounds: int = 3, interval_seconds: int = 60):
    """对启动快照中的中断发布记录做有限轮只读对账，之后退出（不周期扫描新的 publishing）。

    只处理启动时快照到的「重启前遗留」记录，避免误伤当前进程正在正常发布的任务。
    """
    from db_manager import db_manager

    snapshot = list(snapshot or [])
    if not snapshot:
        return

    # 同一账号可能转移过归属，只对当前持有人自己的发布记录进行对账。
    by_account = {}
    for item in snapshot:
        owner = item.get('user_id')
        if owner is None:
            continue
        by_account.setdefault((item['account_id'], owner), []).append(item['log_id'])

    def can_reconcile(account_id, owner):
        return (db_manager.get_cookie_status(account_id)
                and db_manager.access.for_cookie(account_id, 'publish', expected_owner=owner))

    remaining = dict(by_account)
    for round_no in range(1, max(1, max_rounds) + 1):
        if not remaining:
            break
        for key, log_ids in list(remaining.items()):
            account_id, owner = key
            try:
                with db_manager.lock:
                    if not can_reconcile(account_id, owner):
                        del remaining[key]
                        continue
                    cookie_info = db_manager.get_cookie_by_id(account_id)
                cookies_str = str(cookie_info.get('cookies_str') or '').strip() if cookie_info else ''
                if not cookies_str:
                    logger.warning(f"【发布对账】账号 {account_id} 无 Cookie，跳过")
                    del remaining[key]
                    continue
                ok = await _sync_account_items(account_id, cookies_str)
                if not ok:
                    continue  # 本轮同步失败，下轮再试
                with db_manager.lock:
                    if not can_reconcile(account_id, owner):
                        del remaining[key]
                        continue
                    result = db_manager.reconcile_interrupted_publish_logs(log_ids)
                logger.info(
                    f"【发布对账】账号 {account_id} 对账完成: "
                    f"确认发布成功 {result.get('success', 0)} 条, "
                    f"待人工 {result.get('ambiguous', 0)} 条, "
                    f"保持失败 {result.get('kept_failed', 0)} 条"
                )
                del remaining[key]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"【发布对账】账号 {account_id} 对账失败: {type(exc).__name__}")
        if remaining and round_no < max_rounds:
            await asyncio.sleep(max(30, interval_seconds))
