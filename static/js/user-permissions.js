// 权限以服务端为准。用户自己的菜单排序、显隐偏好与权限独立。
(() => {
    'use strict';
    const el = id => document.getElementById(id);
    let current = null;
    window.hasFeature = key => !current || current.is_admin || current.permissions.includes(key);
    window.accessCanOpen = section => {
        if (section === 'about') return current?.is_super_admin === true;
        if (!current) return true;
        if (['user-management', 'data-management', 'logs', 'risk-control-logs'].includes(section)) {
            return current.is_admin;
        }
        const key = current.menu_permissions[section];
        return !key || hasFeature(key);
    };

    window.syncAccessMenu = info => {
        if (!info.authenticated || !info.permissions) return;
        const changed = current && (current.is_admin !== info.is_admin ||
            current.is_super_admin !== info.is_super_admin ||
            current.permissions.join() !== info.permissions.join());
        current = info;
        document.querySelectorAll('[data-super-admin]').forEach(node => {
            node.hidden = current.is_super_admin !== true;
        });
        if (changed) {
            // 重新加载以清除失效的页面内容和先前用户可见的数据。
            location.reload();
            return;
        }
        document.querySelectorAll('#sidebar [data-menu-id]').forEach(node => {
            node.toggleAttribute('data-access-denied', !accessCanOpen(node.dataset.menuId));
        });
        document.querySelectorAll('[data-feature]').forEach(node => {
            node.toggleAttribute('data-access-denied', !hasFeature(node.dataset.feature));
        });
        for (const key of ['ai', 'reply', 'orders', 'items', 'delivery']) {
            document.body.classList.toggle('no-' + key, !hasFeature(key));
        }
    };

    let checking = false;
    async function refreshAccess() {
        if (checking || !current || document.hidden) return;
        if (!localStorage.getItem('auth_token')) {
            location.replace('/login.html');
            return;
        }
        checking = true;
        try {
            const res = await fetch('/verify', {headers: {Authorization: 'Bearer ' + getAuthToken()}});
            if (res.ok) {
                const info = await res.json();
                if (info.authenticated && info.user_id !== current.user_id) location.reload();
                else syncAccessMenu(info);
            }
        } catch { /* 网络恢复后再检查 */ }
        finally { checking = false; }
    }
    setInterval(refreshAccess, 15000);
    document.addEventListener('visibilitychange', refreshAccess);

    if (!el('accessEditor')) return;
    const groupsUrl = '/admin/permission-groups';
    const editor = bootstrap.Modal.getOrCreateInstance(el('accessEditor'));
    let state, editing;
    async function api(path, method = 'GET', data) {
        const response = await fetch(path, {
            method,
            headers: {Authorization: 'Bearer ' + getAuthToken(), 'Content-Type': 'application/json'},
            body: data === undefined ? undefined : JSON.stringify(data)
        });
        const result = await response.json().catch(() => null);
        if (!response.ok || !result) {
            if (response.status === 401) throw new Error('登录已失效，请重新登录');
            throw new Error(typeof result?.detail === 'string' ? result.detail : '操作失败，请检查输入或刷新后重试');
        }
        return result;
    }

    const options = () => state.groups.map(g =>
        `<option value="${g.id}">${escapeHtml(g.name)}</option>`).join('');
    const currentDefault = () => state.groups.find(g => g.is_default).id;
    function renderGroups() {
        const select = el('defaultAccessGroup');
        select.innerHTML = options();
        select.value = currentDefault();
        select.disabled = false;
        el('saveAccessDefault').disabled = true;
        el('newAccessGroup').disabled = false;
        el('accessGroupRows').innerHTML = state.groups.map(group => {
            const reason = group.is_default ? '请先更换默认组' : group.members ? '请先转移成员' : '';
            return `<div class="d-flex gap-2 flex-wrap align-items-center border-top py-2" data-group="${group.id}">
                <span class="fw-semibold group-title">${escapeHtml(group.name)}</span>
                ${group.is_default ? '<span class="badge bg-primary">注册默认</span>' : ''}
                <small class="text-muted">${group.members} 位成员 · 已开通 ${group.permissions.length} / ${Object.keys(state.features).length} 项</small>
                <div class="ms-auto d-flex gap-2">
                    <button type="button" class="btn btn-sm btn-outline-primary" data-edit-group>编辑权限</button>
                    <span title="${reason}"><button type="button" class="btn btn-sm btn-outline-danger" data-delete-group ${reason ? 'disabled' : ''}>删除</button></span>
                </div>
            </div>`;
        }).join('');
        const filter = el('accessFilter');
        const previous = filter.value;
        filter.innerHTML = '<option value="">全部用户组</option><option value="admin">管理员</option>' + options();
        filter.value = [...filter.options].some(o => o.value === previous) ? previous : '';
    }

    function renderUsers() {
        if (!state) return;
        const query = el('accessSearch').value.trim().toLowerCase();
        const group = el('accessFilter').value;
        const users = state.users.filter(u =>
            (!group || group === (u.is_admin ? 'admin' : String(u.group_id))) &&
            (u.username + ' ' + u.email).toLowerCase().includes(query));
        const list = el('usersList');
        list.style.display = 'flex';
        el('noUsers').style.display = users.length ? 'none' : 'block';
        el('noUsers').querySelector('p').textContent = state.users.length ? '没有匹配的用户' : '暂无用户';
        list.innerHTML = users.map(u => {
            const self = state.current_user_id === u.id;
            const count = Object.keys(u.overrides || {}).length;
            return `<div class="col-md-6 col-xl-4 mb-3" data-user="${u.id}">
              <div class="card h-100"><div class="card-body d-flex flex-column">
                <div class="d-flex align-items-start gap-2 justify-content-between mb-2">
                  <strong class="text-break">${escapeHtml(u.username)}</strong>
                  <span class="badge text-wrap text-break ${u.is_admin ? 'bg-danger' : 'bg-primary'}">${u.is_admin ? '管理员' : escapeHtml(u.group_name)}</span>
                </div>
                <div class="small text-muted text-break"><i class="bi bi-envelope me-1"></i>${escapeHtml(u.email)}</div>
                <div class="small text-muted">注册于 ${escapeHtml(u.created_at)}</div>
                <div class="small text-muted mb-2">${u.cookie_count} 个账号 · ${u.card_count} 张卡券</div>
                <div class="small mb-2">${u.is_admin ? '全部管理权限' : `已开通 ${u.permissions.length} 项 · ${count ? '个人设置 ' + count + ' 项' : '全部继承'}`}</div>
                <div class="d-flex gap-2 flex-wrap mt-auto align-items-center">
                  ${u.is_admin ? '' : '<button class="btn btn-sm btn-primary" data-member>设置权限</button>'}
                  ${self ? '<span class="small text-muted">当前用户</span>' : `
                    <button class="btn btn-sm btn-outline-secondary" data-admin>${u.is_admin ? '取消管理员' : '设为管理员'}</button>
                    <button class="btn btn-sm btn-outline-danger ms-auto" data-delete-user title="删除用户" aria-label="删除用户"><i class="bi bi-trash"></i></button>`}
                </div>
              </div></div>
            </div>`;
        }).join('');
    }

    window.loadUsers = async () => {
        el('loadingUsers').style.display = 'block';
        try {
            state = await api('/admin/users');
            el('totalUsers').textContent = state.users.length;
            el('totalUserCookies').textContent = state.users.reduce((n, u) => n + u.cookie_count, 0);
            el('totalUserCards').textContent = state.users.reduce((n, u) => n + u.card_count, 0);
            renderGroups();
            renderUsers();
            return true;
        } catch (error) {
            showToast(error.message, 'danger');
            return false;
        } finally {
            el('loadingUsers').style.display = 'none';
        }
    };

    function openEditor(member, group) {
        editing = {member, group};
        el('accessError').textContent = '';
        el('accessTitle').textContent = member ? '设置权限 · ' + member.username : group ? '编辑用户组' : '新增用户组';
        el('accessFields').innerHTML = member ? `
            <label class="form-label" for="memberGroup">所属用户组</label>
            <select class="form-select" id="memberGroup">${options()}</select>
            <div class="form-text">个人设置优先。换组会保留个人设置，选择“继承”即可跟随组权限。</div>` : `
            <label class="form-label" for="groupName">用户组名称</label>
            <input class="form-control" id="groupName" required maxlength="32" value="${escapeHtml(group?.name)}" placeholder="例如 试用用户">
            <div class="form-text">${group ? `保存后影响本组 ${group.members} 位普通用户，个人设置保持不变。` : '勾选该组成员可用的功能。'}</div>`;
        if (member) el('memberGroup').value = member.group_id;
        el('accessActions').innerHTML = member ?
            '<button type="button" class="btn btn-sm btn-outline-secondary" data-bulk="inherit">全部继承</button>' :
            '<button type="button" class="btn btn-sm btn-outline-primary" data-bulk="all">全选</button><button type="button" class="btn btn-sm btn-outline-secondary" data-bulk="none">清空</button>';
        el('accessOptions').innerHTML = Object.entries(state.features).map(([key, label]) => `
            <div class="col-md-6">
              <div class="permission-line d-flex gap-2 align-items-center justify-content-between">
                <label class="flex-grow-1" for="perm-${key}">${escapeHtml(label)}
                    ${member ? `<small class="d-block" id="effective-${key}"></small>` : ''}
                </label>
                ${member ? `<select class="form-select form-select-sm" id="perm-${key}">
                    <option value="">继承</option><option value="allow">允许</option><option value="deny">禁止</option>
                </select>` : `<div class="form-check form-switch mb-0"><input id="perm-${key}" class="form-check-input"
                    type="checkbox" role="switch" ${group?.permissions.includes(key) ? 'checked' : ''}></div>`}
              </div>
            </div>`).join('');
        if (member) {
            for (const [key, enabled] of Object.entries(member.overrides)) {
                if (el('perm-' + key)) el('perm-' + key).value = enabled ? 'allow' : 'deny';
            }
        }
        preview();
        editor.show();
    }

    function preview() {
        const features = Object.keys(state.features);
        const group = editing.member && state.groups.find(g => g.id === Number(el('memberGroup').value));
        let count = 0;
        for (const key of features) {
            const field = el('perm-' + key);
            let enabled = field.checked;
            if (group) {
                enabled = field.value ? field.value === 'allow' : group.permissions.includes(key);
                const status = el('effective-' + key);
                status.textContent = (field.value ? '个人' : '组内') + (enabled ? '允许' : '禁止');
                status.className = 'd-block ' + (enabled ? 'text-success' : 'text-muted');
            }
            if (enabled) count++;
        }
        el('accessSummary').textContent = `实际开通 ${count} / ${features.length} 项`;
    }

    el('accessForm').addEventListener('change', preview);
    el('accessActions').onclick = e => {
        if (!e.target.dataset.bulk) return;
        el('accessOptions').querySelectorAll('input,select').forEach(field => {
            if (editing.member) field.value = '';
            else field.checked = e.target.dataset.bulk === 'all';
        });
        preview();
    };

    el('accessForm').onsubmit = async event => {
        event.preventDefault();
        const button = el('saveAccess');
        if (button.disabled) return;
        const {member, group} = editing;
        const keys = Object.keys(state.features);
        button.disabled = true;
        try {
            if (member) {
                const overrides = {};
                keys.forEach(key => {
                    const choice = el('perm-' + key).value;
                    if (choice) overrides[key] = choice === 'allow';
                });
                await api('/admin/users/' + member.id + '/permissions', 'PUT',
                    {group_id: Number(el('memberGroup').value), overrides});
            } else {
                await api(group ? groupsUrl + '/' + group.id : groupsUrl, group ? 'PUT' : 'POST',
                    {name: el('groupName').value.trim(), permissions: keys.filter(k => el('perm-' + k).checked)});
            }
            editor.hide();
            showToast(member ? '用户权限已保存' : '用户组已保存', 'success');
            await loadUsers();
        } catch (error) {
            el('accessError').textContent = error.message;
        } finally {
            button.disabled = false;
        }
    };

    el('accessSearch').oninput = renderUsers;
    el('accessFilter').onchange = renderUsers;
    el('newAccessGroup').onclick = () => openEditor(null, null);
    el('defaultAccessGroup').onchange = e => {
        el('saveAccessDefault').disabled = Number(e.target.value) === currentDefault();
    };
    el('saveAccessDefault').onclick = async () => {
        el('saveAccessDefault').disabled = true;
        try {
            await api(groupsUrl + '/' + el('defaultAccessGroup').value + '/default', 'PUT');
            showToast('注册默认组已更新', 'success');
            await loadUsers();
        } catch (error) {
            showToast(error.message, 'danger');
            el('saveAccessDefault').disabled = false;
        }
    };
    el('accessGroupRows').onclick = async e => {
        const button = e.target.closest('button');
        if (!button || button.disabled) return;
        const group = state.groups.find(g => g.id === Number(button.closest('[data-group]').dataset.group));
        if (button.hasAttribute('data-edit-group')) return openEditor(null, group);
        if (!confirm(`确认删除“${group.name}”用户组？`)) return;
        try {
            await api(groupsUrl + '/' + group.id, 'DELETE');
            await loadUsers();
            showToast('用户组已删除', 'success');
        } catch (error) {
            showToast(error.message, 'danger');
        }
    };
    el('usersList').onclick = e => {
        const button = e.target.closest('button');
        if (!button) return;
        const u = state.users.find(user => user.id === Number(button.closest('[data-user]').dataset.user));
        if (button.hasAttribute('data-member')) openEditor(u, null);
        if (button.hasAttribute('data-admin')) toggleUserAdmin(u.id, u.username, !u.is_admin);
        if (button.hasAttribute('data-delete-user')) deleteUser(u.id, u.username);
    };
})();
