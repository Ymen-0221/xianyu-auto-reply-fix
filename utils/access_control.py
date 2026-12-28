"""普通用户的功能权限。组负责基线，个人例外优先，管理员身份由 users 表单独控制。"""
import json
import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel, Field, StrictBool

FEATURES = {
    'accounts': '账号管理',
    'items': '商品管理与擦亮',
    'publish': '商品发布与续售',
    'orders': '订单、销售与评价',
    'reply': '关键词、默认与商品回复',
    'ai': 'AI 回复',
    'filters': '消息过滤规则',
    'cards': '卡券管理',
    'delivery': '发货与发货规则',
    'notifications': '通知渠道与推送',
    'chat': '在线客服',
    'blacklist': '黑名单管理',
    'external': '外部 API 授权',
}
MENUS = {
    'accounts': 'accounts', 'items': 'items', 'orders': 'orders',
    'item-publish': 'publish', 'publish-manage': 'publish',
    'auto-reply': 'reply', 'items-reply': 'reply', 'message-filters': 'filters',
    'cards': 'cards', 'auto-delivery': 'delivery', 'online-im': 'chat',
    'blacklist': 'blacklist', 'notification-channels': 'notifications',
    'message-notifications': 'notifications',
}


class GroupInput(BaseModel, extra='forbid'):
    name: str = Field(min_length=1, max_length=32)
    permissions: list[str]


class MemberInput(BaseModel, extra='forbid'):
    group_id: int = Field(strict=True, gt=0)
    overrides: dict[str, StrictBool]


def initialize_access(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS permission_groups (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        permissions TEXT NOT NULL, is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1))
    )""")
    cursor.execute("""CREATE UNIQUE INDEX IF NOT EXISTS single_default_group
                      ON permission_groups(is_default) WHERE is_default=1""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS user_permissions (
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        group_id INTEGER NOT NULL REFERENCES permission_groups(id),
        overrides TEXT NOT NULL DEFAULT '{}'
    )""")
    cursor.execute("""INSERT INTO permission_groups(name, permissions, is_default)
                      SELECT '普通用户', ?, 1 WHERE NOT EXISTS (SELECT 1 FROM permission_groups)""",
                   (json.dumps(list(FEATURES)),))
    cursor.execute("""INSERT OR IGNORE INTO user_permissions(user_id, group_id)
                      SELECT users.id, g.id FROM users JOIN permission_groups g ON g.is_default=1""")
    # 用户和默认组关系在同一条注册语句内写入。兼容旧库未开启 foreign_keys 的情况。
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS assign_default_group AFTER INSERT ON users BEGIN
        INSERT INTO user_permissions(user_id, group_id)
        VALUES (NEW.id, (SELECT id FROM permission_groups WHERE is_default=1));
    END""")
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS remove_group_member AFTER DELETE ON users BEGIN
        DELETE FROM user_permissions WHERE user_id=OLD.id;
    END""")


def effective_permissions(base, overrides):
    return [key for key in FEATURES if overrides.get(key, key in base)]


class AccessControl:
    def __init__(self, db):
        self.db = db

    def profile(self, user_id):
        with self.db.lock:
            row = self.db.conn.execute("""
                SELECT u.is_admin, u.username, g.id, g.name, g.permissions, m.overrides
                FROM users u LEFT JOIN user_permissions m ON m.user_id=u.id
                LEFT JOIN permission_groups g ON g.id=m.group_id
                WHERE u.id=? AND u.is_active=1
            """, (user_id,)).fetchone()
        if not row:
            return None
        admin = bool(row[0]) or row[1] == 'admin'
        overrides = json.loads(row[5] or '{}')
        permissions = list(FEATURES) if admin else (
            effective_permissions(json.loads(row[4]), overrides) if row[2] else []
        )
        return dict(is_admin=admin, group_id=row[2], group_name=row[3],
                    overrides=overrides, permissions=permissions)

    def allows(self, user_id, *keys):
        profile = self.profile(user_id)
        return bool(profile and all(k in profile['permissions'] for k in keys))

    def for_cookie(self, cookie_id, key, *, expected_owner=None):
        with self.db.lock:
            owner = self.db.conn.execute('SELECT user_id FROM cookies WHERE id=?', (cookie_id,)).fetchone()
            return bool(owner and (expected_owner is None or owner[0] == expected_owner)
                        and self.allows(owner[0], key))

    def chat_stream_allowed(self, user_id, token_id, cookie_id=None):
        """心跳检查功能和授权。转发消息时还要检查账号是否仍属于订阅者。"""
        from utils.external_delivery import token_has_scope

        with self.db.lock:
            required = ('chat', 'external') if token_id is not None else ('chat',)
            if not self.allows(user_id, *required):
                return False
            if cookie_id is not None and not self.db.conn.execute(
                'SELECT 1 FROM cookies WHERE id=? AND user_id=?', (cookie_id, user_id)
            ).fetchone():
                return False
            if token_id is None:
                return True
            row = self.db.conn.execute(
                'SELECT status, scopes FROM external_api_tokens WHERE id=? AND user_id=?',
                (token_id, user_id),
            ).fetchone()
            return bool(row and token_has_scope(dict(status=row[0], scopes=row[1]), 'messages:stream'))

    def directory(self):
        """列表只取账号、卡券计数，不加载账号凭据和卡券内容。"""
        with self.db.lock:
            counts = dict(self.db.conn.execute('SELECT user_id, count(*) FROM cookies GROUP BY user_id'))
            cards = dict(self.db.conn.execute('SELECT user_id, count(*) FROM cards GROUP BY user_id'))
            users = self.db.get_all_users()
            for user in users:
                uid = user['id']
                user.update(self.profile(uid) or {})
                user.update(cookie_count=counts.get(uid, 0), card_count=cards.get(uid, 0))
            return {'users': users, 'groups': self.groups(), 'features': FEATURES}

    def groups(self):
        with self.db.lock:
            rows = self.db.conn.execute("""
                SELECT g.id, g.name, g.permissions, g.is_default, count(u.id)
                FROM permission_groups g LEFT JOIN user_permissions m ON m.group_id=g.id
                LEFT JOIN users u ON u.id=m.user_id AND NOT u.is_admin AND u.username!='admin'
                GROUP BY g.id ORDER BY g.is_default DESC, g.id
            """).fetchall()
        return [dict(id=i, name=name, permissions=json.loads(keys), is_default=bool(default),
                     members=count) for i, name, keys, default, count in rows]

    def _group(self, group_id):
        row = self.db.conn.execute('SELECT is_default FROM permission_groups WHERE id=?', (group_id,)).fetchone()
        if not row:
            raise HTTPException(404, '用户组已不存在，请刷新')
        return bool(row[0])

    def save_group(self, data, group_id=None):
        name = data.name.strip()
        if not name or any(ord(c) < 32 for c in name):
            raise HTTPException(400, '请填写有效的用户组名称')
        if set(data.permissions) - FEATURES.keys():
            raise HTTPException(400, '存在未知权限')
        keys = json.dumps([k for k in FEATURES if k in data.permissions])
        try:
            with self.db.lock, self.db.conn as conn:
                if group_id is None:
                    return conn.execute('INSERT INTO permission_groups(name,permissions) VALUES (?,?)',
                                        (name, keys)).lastrowid
                self._group(group_id)
                conn.execute('UPDATE permission_groups SET name=?, permissions=? WHERE id=?',
                             (name, keys, group_id))
                return group_id
        except sqlite3.IntegrityError:
            raise HTTPException(409, '用户组名称已存在')

    def make_default(self, group_id):
        with self.db.lock, self.db.conn as conn:
            self._group(group_id)
            conn.execute('UPDATE permission_groups SET is_default=0 WHERE is_default=1')
            conn.execute('UPDATE permission_groups SET is_default=1 WHERE id=?', (group_id,))

    def delete_group(self, group_id):
        with self.db.lock, self.db.conn as conn:
            if self._group(group_id):
                raise HTTPException(409, '请先指定其他注册默认组')
            if conn.execute("""SELECT 1 FROM user_permissions m JOIN users u ON u.id=m.user_id
                               WHERE group_id=? AND NOT u.is_admin AND u.username!='admin' LIMIT 1""",
                            (group_id,)).fetchone():
                raise HTTPException(409, '该组仍有成员，请先把成员移到其他组')
            # 管理员不受组权限限制。删除其原组时，将降级后的归属改为当前默认组。
            conn.execute("""UPDATE user_permissions SET group_id=(
                         SELECT id FROM permission_groups WHERE is_default=1) WHERE group_id=?""", (group_id,))
            conn.execute('DELETE FROM permission_groups WHERE id=?', (group_id,))

    def set_member(self, user_id, data):
        if data.overrides.keys() - FEATURES.keys():
            raise HTTPException(400, '存在未知权限')
        with self.db.lock, self.db.conn as conn:
            profile = self.profile(user_id)
            if not profile:
                raise HTTPException(404, '用户不存在或已停用')
            if profile['is_admin']:
                raise HTTPException(400, '管理员拥有全部权限，请先取消管理员身份')
            self._group(data.group_id)
            conn.execute("""INSERT INTO user_permissions(user_id,group_id,overrides) VALUES (?,?,?)
                        ON CONFLICT(user_id) DO UPDATE SET group_id=excluded.group_id,
                        overrides=excluded.overrides""",
                         (user_id, data.group_id, json.dumps(data.overrides)))
            return self.profile(user_id)


# 使用 FastAPI 已匹配的路由模板，避免按 URL 字符串猜测资源类型。
MODULE_ROUTES = {
    'accounts': 'cookie cookies manual-cookie-import password-login qr-login qr-login-lite face-verification api/login-audit',
    'items': 'items scheduled-tasks accounts',
    'publish': 'product-materials publish-logs product-publish item-publish api/auto-relist',
    'orders': 'api/orders api/sales api/auto-comment api/auto-red-flower api/task-logs',
    'reply': 'keywords keywords-with-item-id keywords-with-type keywords-import keywords-export default-replies itemReplays item-reply xianyu debug',
    'ai': 'ai-reply-settings ai-config-presets ai-reply-test ai-reply-models',
    'filters': 'api/message-filters',
    'cards': 'cards',
    'delivery': 'delivery-rules delivery-logs api/external-delivery-requests',
    'notifications': 'notification-channels message-notifications notification-templates',
    'chat': 'api/chat send-message send-image',
    'blacklist': 'api/blacklist',
    'external': 'api/external-tokens api/external',
}
ROUTES = {root: key for key, roots in MODULE_ROUTES.items() for root in roots.split()}


def required_features(method, path):
    parts = path.strip('/').split('/')
    root = '/'.join(parts[:2]) if parts[0] == 'api' else parts[0]
    if root in ('backup', 'system'):
        # 旧版用户备份和缓存重载横跨多个模块。
        return set(FEATURES)
    if root == 'cookies':
        if method == 'GET' and path in ('/cookies', '/cookies/details'):
            return set()  # 账号选择器共用，只在有账号管理权限时下发详情。
        if len(parts) > 2:
            flag = parts[2]
            if flag in ('auto-comment', 'auto-red-flower', 'rate-thanks', 'comment-templates'):
                return {'orders'}
            if flag == 'auto-confirm':
                return {'delivery'}
            if flag == 'ai-manual-pause':
                return {'ai'}
            if flag == 'conversations':
                return {'chat'}
            if flag == 'pause-duration':
                return {'reply'}
    if root == 'api/orders' and parts[-1] in ('deliver', 'confirm-retry'):
        return {'orders', 'delivery'}
    if method == 'GET' and path == '/api/external/orders/count':
        return {'external', 'orders'}
    if root == 'api/external' and parts[2] != 'token-info':
        return {'external', 'delivery', 'orders'}
    if root == 'api/chat':
        if parts[2] in ('connect', 'disconnect'):
            return {'chat', 'accounts'}
        if parts[2] in ('blacklist-status', 'blacklist-toggle'):
            return {'chat', 'blacklist'}
        if parts[2] == 'keywords':
            return {'chat', 'reply'}
        if parts[2] in ('ai-pause','ai-memory'):
            return {'chat', 'ai'}
    if root == 'api/ai-product':
        return {'items','ai','chat'} if parts[-1] in ('followups','finish') else {'items','ai'}
    if root == 'delivery-rules' and len(parts) > 1 and parts[1] == 'item-specs':
        return {'delivery', 'items'}
    if root == 'api/sku-delivery':
        return {'items','delivery','cards'}
    if root == 'items' and parts[-1] == 'multi-quantity-delivery':
        return {'items', 'delivery'}
    return {ROUTES[root]} if root in ROUTES else set()


def authorize(request, profile, *, external=False):
    if not profile:
        raise HTTPException(401, '用户不存在或已停用')
    path = request.scope['route'].path
    required = required_features(request.method, path)
    allowed = set(profile['permissions'])
    if external:
        required.add('external')
        # 后台共用的账号选择器和公开设置不影响外部账号读取的权限要求。
        if path in ('/cookies/details', '/system-settings'):
            required.add('accounts')
    if path == '/upload-image' and not allowed.intersection({'reply', 'cards', 'chat', 'publish', 'items'}):
        raise HTTPException(403, '没有图片上传权限')
    if required - allowed:
        labels = '、'.join(FEATURES[key] for key in sorted(required - allowed))
        raise HTTPException(403, f'未开通{labels}权限，请联系管理员')
