// 只在当前弹窗里保留测试轮次，不写入账号或浏览器存储。
const aiMemory = (() => {
    const el = id => document.getElementById(id);
    const defaults = { enabled:true, manual:true, rules:true, merge:true, summary:true, remote:false, separate_items:true };
    let turns = [], generation = 0, previewRequest = 0, previewOpen = false;

    function updateControls() {
        const on = el('memory-enabled').checked;
        for (const key of ['manual', 'rules', 'summary', 'separate_items', 'limit']) {
            el('memory-' + key).disabled = !on;
        }
        const remoteAllowed = on && el('memory-manual').checked && el('memory-rules').checked &&
            (!window.hasFeature || hasFeature('chat'));
        el('memory-remote').disabled = !remoteAllowed;
        if (!remoteAllowed) el('memory-remote').checked = false;
        el('memory-remote-info').hidden = remoteAllowed;
        el('aiTrialMode').textContent = on ? '连续测试会带入前几轮对话，仅在此窗口保留。' : '记忆已关闭，每次测试都是新对话。';
    }

    function resetTrial() {
        generation++;
        turns = [];
        el('aiTrialHistory').replaceChildren();
        el('testResult').style.display = 'none';
        el('testReplyContent').replaceChildren();
        el('testMessage').value = el('testMessage').defaultValue;
    }

    function load(opts = {}) {
        resetTrial();
        for (const [key,initial] of Object.entries(defaults)) el('memory-' + key).checked = opts[key] ?? initial;
        el('memory-limit').value = opts.limit ?? 40;
        el('memory-delay').value = opts.delay ?? '';
        updateControls();
    }

    function read(validate) {
        const limit = el('memory-limit'), delay = el('memory-delay');
        if (validate && ((!limit.disabled && !limit.reportValidity()) || !delay.reportValidity())) return null;
        const values = { limit:limit.valueAsNumber || 40, delay:delay.value === '' ? null : delay.valueAsNumber };
        for (const key of Object.keys(defaults)) values[key] = el('memory-' + key).checked;
        return values;
    }

    function record(question, answer) {
        if (!el('memory-enabled').checked) return;
        turns.push({question, answer:String(answer).slice(0,4000)});
        turns = turns.slice(-50);
        const box = el('aiTrialHistory');
        const row = document.createElement('div');
        row.className = 'border-start border-3 ps-2 mb-2 text-break';
        row.style.whiteSpace = 'pre-wrap';
        row.textContent = '买家 · ' + question + '\n客服 · ' + answer;
        box.appendChild(row);
        if (box.children.length > 50) box.firstElementChild.remove();
        box.scrollTop = box.scrollHeight;
        if (el('testMessage').value.trim() === question) el('testMessage').value = '';
    }

    async function inspect() {
        const account = chatCurrentCookieId, chat = chatCurrentChatId;
        if (!account || !chat || previewOpen) return;
        previewOpen = true;
        const requestId = ++previewRequest;
        const active = () => requestId === previewRequest && account === chatCurrentCookieId && chat === chatCurrentChatId;
        const url = apiBase + '/api/chat/ai-memory?' + new URLSearchParams({cookie_id:account,chat_id:chat});
        const headers = {Authorization:'Bearer ' + getAuthToken()};
        const modal = bootstrap.Modal.getOrCreateInstance(el('memoryPreview'));
        const box = el('memoryContent');
        const clear = el('memoryClear');
        box.textContent = '正在读取…';
        clear.disabled = true;
        // Bootstrap ignores hide() until the opening transition is complete.
        const shown = new Promise(resolve => {
            el('memoryPreview').addEventListener('shown.bs.modal', resolve, {once:true});
        });
        modal.show();
        try {
            const res = await fetch(url,{headers,cache:'no-store'});
            if (!res.ok) throw new Error(res.status === 403 ? '需要在线客服和 AI 回复权限' : '读取上下文失败');
            const {context} = await res.json();
            if (!active()) return;
            box.textContent = context ? [
                '选答时间  ' + new Date(context.time * 1000).toLocaleString(),
                '答复来源  ' + (context.source || '模型生成') + ' · 公开问答 ' + (context.answer_count || 0) + ' 条',
                '同商品常见咨询  ' + (context.topics?.join('、') || '无'),
                '早期摘录\n' + (context.summary.join('\n') || '无'),
                '近期对话\n' + (context.history.join('\n') || '无'),
                '本轮买家消息\n' + context.current
            ].join('\n\n') : '暂无最近的模型请求。启用 AI 后，实际触发的对话会显示在这里。';
            await shown;
            if (!active()) return;
            clear.disabled = false;
            clear.onclick = async () => {
                if (!active() || !confirm('清除当前会话所有商品的 AI 记忆？聊天记录会保留，后续 AI 不再使用清除前的内容。')) return;
                clear.disabled = true;
                try {
                    const r = await fetch(url,{headers,method:'DELETE'});
                    if (!r.ok) throw new Error();
                    if (!active()) return;
                    box.replaceChildren();
                    modal.hide();
                    showToast('已清除当前会话的 AI 记忆，聊天记录已保留','success');
                } catch {
                    if (!active()) return;
                    clear.disabled = false;
                    showToast('清除记忆失败，请重试','danger');
                }
            };
        } catch (e) {
            if (active()) box.textContent = e.message || '暂时无法读取上下文';
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        el('memoryOptions').addEventListener('change',updateControls);
        el('memory-enabled').addEventListener('change',resetTrial);
        el('aiReplyConfigModal').addEventListener('hidden.bs.modal',resetTrial);
        el('memoryPreview').addEventListener('hidden.bs.modal',() => {
            previewRequest++;
            previewOpen = false;
            el('memoryContent').replaceChildren();
            el('memoryClear').onclick = null;
        });
    });
    return {load,read,record,resetTrial,inspect,history:() => turns.slice(),generation:() => generation};
})();
