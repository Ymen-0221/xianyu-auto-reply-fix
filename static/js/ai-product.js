window.aiProduct = (() => {
    'use strict';
    const el = id => document.getElementById(id);
    const allowed = () => ['ai','items'].every(k => window.hasFeature?.(k));
    const modal = () => bootstrap.Modal.getOrCreateInstance(el('productKnowledge'));
    const rows = () => el('approvedAnswers');
    const make = (tag,cls,text) => {
        const node = document.createElement(tag);
        node.className = cls;
        if (text !== undefined) node.textContent = text;
        return node;
    };
    const button = (text,fn,style='outline-primary') => {
        const b = make('button','btn btn-sm btn-'+style,text);
        b.type = 'button';
        b.onclick = fn;
        return b;
    };
    let epoch = 0, selected = null, dirty = false, busy = false, prefill = '';
    const discard = () => !dirty || confirm('放弃未保存的商品经验？');
    function note(text='',error=false) {
        const status = el('knowledgeFeedback');
        status.classList.toggle('text-danger',error);
        status.classList.toggle('text-success',!error);
        status.textContent = text;
    }
    async function api(name,params={},method='GET',body) {
        const response = await fetch(apiBase+'/api/ai-product/'+name+'?'+new URLSearchParams(params),{
            method,cache:'no-store',
            headers:{Authorization:'Bearer '+getAuthToken(),'Content-Type':'application/json'},
            body:body ? JSON.stringify(body) : undefined
        });
        const result = await response.json();
        if (!response.ok) {
            const detail = result.detail;
            const message = Array.isArray(detail) ? detail[0]?.msg?.replace(/^Value error, /,'') : detail;
            throw new Error(typeof message==='string' ? message : '无法完成操作，请刷新重试');
        }
        return result;
    }
    function reset() {
        ++epoch;
        selected = null;
        dirty = false;
        note();
        for (const id of ['knowledgeForm','knowledgeSave','knowledgeBack','trialList','trialPending','trialSuggestion'])
            el(id).hidden = true;
        el('knowledgeForm').reset();
        for (const id of ['knowledgeItem','knowledgeScope','trialList','productTopics','draftList','approvedAnswers','trialSuggestion','skuOffers','pricePreview'])
            el(id).replaceChildren();
    }
    async function load(title,action) {
        if (busy || !discard()) return;
        reset();
        const id = epoch;
        el('knowledgeHeading').textContent = title;
        el('knowledgeLoading').textContent = '正在读取…';
        el('productKnowledge').querySelector('.modal-body').scrollTop = 0;
        modal().show();
        try {
            await action(() => id===epoch);
        } catch (e) {
            if (id===epoch) note(e.message,true);
        } finally {
            if (id===epoch) el('knowledgeLoading').textContent = '';
        }
    }
    let trial = 0;
    function changed(e) {
        ++trial;
        el('pricePreview').textContent = '';
        if (e?.target !== el('priceQuery')) { dirty = true; note(); }
    }

    function addOffer(row={}, synced=null) {
        const card = make('div','border rounded p-2 mb-2');
        const line = make('div','row g-2 align-items-end');
        const field = (title, value, hint, length) => {
            const label = make('label','col-12 col-sm mb-0 small',title);
            const box = make('input','form-control form-control-sm mt-1');
            box.setAttribute('aria-label',title);
            box.placeholder = hint;
            box.value = value || '';
            box.maxLength = length;
            label.append(box);
            line.append(label);
            return box;
        };
        const name = field('规格名称',row.name || synced?.name,'与商品规格一致',303);
        const alias = field('简称',row.alias,'选填',60);
        const price = field('AI 报价（元）',row.price,synced?.price ? '同步价 '+synced.price : '暂无同步价',11);
        price.inputMode = 'decimal';
        price.type = 'number';
        price.min = '0';
        price.max = '99999999.99';
        price.step = '0.01';
        name.required = true;
        name.readOnly = Boolean(synced);
        price.required = !synced || !!alias.value;
        alias.oninput = () => { price.required = !synced || !!alias.value.trim(); };
        const actions = make('div','col-auto');
        actions.append(button(synced?'清空':'移除',() => {
            if (synced) {
                price.value = alias.value = '';
                price.required = false;
            } else card.remove();
            changed();
        },'outline-secondary'));
        line.append(actions);
        card.append(line);
        el('skuOffers').append(card);
        if (!synced && !row.name) { changed(); name.focus(); }
    }
    function readOffers() {
        const offers = [];
        for (const card of el('skuOffers').children) {
            const [name,alias,price] = card.querySelectorAll('input');
            for (const box of [name,alias,price]) if (!box.reportValidity()) return null;
            if (price.value) offers.push({name:name.value.trim(),alias:alias.value.trim(),price:price.value});
        }
        return offers;
    }
    async function tryPrice() {
        const prices = readOffers(), question = el('priceQuery').value.trim();
        if (!selected || !prices) return;
        if (!question) { el('priceQuery').focus(); return; }
        const id = ++trial, request = epoch;
        const preview = el('pricePreview');
        preview.textContent = '正在试算…';
        try {
            const result = await api('quote',selected.params,'POST',{prices,question});
            if (id===trial && request===epoch) preview.textContent =
                result.reply ? '试算结果 · '+result.reply : '未触发 SKU 报价。试算不会调用模型或发送消息。';
        } catch (e) {
            if (id===trial && request===epoch) preview.textContent = e.message;
        }
    }
    function count() {
        el('answerCount').textContent = rows().childElementCount+' / 30';
        el('addAnswer').disabled = rows().childElementCount>=30;
    }
    function add(row={},focus=true) {
        if (rows().childElementCount>=30) {
            note('最多保存 30 组公开问答',true);
            return false;
        }
        const card = make('div','border rounded p-2 mb-2');
        const top = make('div','d-flex gap-2 mb-2');
        const q = make('input','form-control');
        const a = make('textarea','form-control');
        for (const [input,label,value,len] of [[q,'买家常问的问题',row.question,100],[a,'可以公开的回答',row.answer,400]]) {
            input.placeholder = label;
            input.setAttribute('aria-label',label);
            input.maxLength = len;
            input.minLength = 2;
            input.required = true;
            input.value = value || '';
        }
        a.rows = 2;
        top.append(q,button('移除',() => { card.remove(); count(); changed(); },'outline-danger'));
        card.append(top,a);
        rows().append(card);
        count();
        if (focus) { changed(); q.focus(); }
        return true;
    }
    function open(account,item,back=false) {
        if (!allowed() || !item || String(item).startsWith('auto_')) return showToast('请先选择已同步的商品','warning');
        const params = {account,item};
        return load('商品经验',async active => {
            el('knowledgeBack').hidden = !back;
            const result = await api('config',params);
            if (!active()) return;
            const {config,title,pending,drafts,topics,suggestion} = result;
            selected = {params,revision:config.revision};
            el('knowledgeItem').textContent = title;
            el('knowledgeScope').textContent = account+' · 商品 '+item+
                (result.ai_enabled ? ' · AI 回复已开启' : ' · AI 回复未开启，请在账号管理中启用');
            const synced = new Map(result.sku_prices.map(r => [r.name,r]));
            for (const row of config.prices) {
                addOffer(row,synced.get(row.name));
                synced.delete(row.name);
            }
            for (const row of synced.values()) addOffer({},row);
            el('trialUrl').value = config.trial_url;
            if (suggestion) {
                el('trialSuggestion').hidden = false;
                el('trialSuggestion').append(make('p','small mb-1','商品说明中有试玩地址，请确认可以公开后再使用。'+suggestion),
                    button('填入地址',() => { el('trialUrl').value=suggestion; changed(); }));
            }
            el('trialPending').hidden = !pending.length;
            el('trialPending').textContent = '查看试玩待跟进（本商品 '+pending.length+' 条）';
            for (const [label,n] of Object.entries(topics))
                el('productTopics').append(make('span','border rounded-pill small px-2 py-1',label+' · '+n+' 个会话'));
            el('topicNote').textContent = result.summarize ?
                (Object.keys(topics).length ? '按最近 500 条咨询统计。至少两个其他会话提到的话题才会提供给模型。' : '还没有识别到常见咨询。') +
                (result.manual ? '' : '人工回复记忆已关闭。') : '自动归纳需要在线客服权限，并开启对话记忆和要点提取。';
            el('answerSuggestions').hidden = !drafts.length;
            for (const draft of drafts) {
                const card = make('div','border-start border-3 ps-3 mb-3');
                const accept = button('加入问答',() => {
                    if (add(draft)) { accept.disabled=true; accept.textContent='已加入，待保存'; }
                });
                card.append(make('div','fw-semibold',draft.question),make('div','mb-2',draft.answer),
                    make('span','small text-muted me-2','出现 '+draft.count+' 次'),accept);
                el('draftList').append(card);
            }
            for (const row of config.answers) add(row,false);
            count();
            el('knowledgeSave').hidden = el('knowledgeForm').hidden = false;
        });
    }
    async function save(event) {
        event.preventDefault();
        if (!selected || busy) return;
        const prices = readOffers();
        if (!prices) return;
        const payload = {
            prices,revision:selected.revision,trial_url:el('trialUrl').value.trim(),
            answers:Array.from(rows().children,row => ({
                question:row.querySelector('input').value.trim(),answer:row.querySelector('textarea').value.trim()
            }))
        };
        el('knowledgeSave').disabled = busy = true;
        el('knowledgeForm').inert = true;
        try {
            const updated = await api('config',selected.params,'PUT',payload);
            selected.revision = updated.revision;
            dirty = false;
            note('已保存，下次 AI 回复生效');
            for (const b of el('draftList').querySelectorAll('button:disabled')) b.textContent='已处理';
        } catch (e) { note(e.message,true); }
        finally {
            el('knowledgeSave').disabled = busy = false;
            el('knowledgeForm').inert = false;
        }
    }
    function queue() {
        if (!allowed() || !hasFeature('chat')) return;
        return load('试玩待跟进',async active => {
            const jobs = await api('followups');
            if (!active()) return;
            const box = el('trialList');
            box.hidden = false;
            box.append(make('p','small text-muted','每个账号从最近 3000 条可用聊天记录中查找，最多显示最新 100 条。需开启对话记忆。补发前请核对聊天内容，系统不会自动群发。'));
            if (!jobs.length) box.append(make('div','text-center py-4','暂时没有需要跟进的试玩请求'));
            for (const job of jobs) {
                const card = make('div','py-3 border-top');
                const status = job.ready ? '已有链接' : job.available ? '缺少链接' : '商品待同步';
                const actions = make('div','d-flex gap-2 flex-wrap mt-2');
                if (job.available) actions.append(button('商品经验',() => open(job.account,job.item,true)));
                actions.append(button(job.ready?'去补发':'查看会话',() => visit(job),'primary'),
                    button('标记完成',async () => {
                        if (busy || !confirm('标记为已处理？此操作不会发送消息。')) return;
                        busy = true;
                        try {
                            await api('finish',{account:job.account,message_id:job.id},'POST');
                        } catch (e) { note(e.message,true); return; }
                        finally { busy=false; }
                        queue();
                    },'outline-secondary'));
                card.append(make('div','fw-semibold',job.title+' · '+status),
                    make('div','small text-muted',job.account+' · 商品 '+job.item+' · 会话 '+job.chat),
                    make('div','small text-muted',new Date(job.time.replace(' ','T')+'Z').toLocaleString()),actions);
                box.append(card);
            }
        });
    }
    function clearPrefill() {
        const input = el('chatInputBox');
        if (prefill && input.value===prefill) input.value='';
        prefill = '';
    }
    async function visit(job) {
        const input = el('chatInputBox');
        if (busy) return;
        if (input.value.trim()) return note('请先处理在线客服中尚未发送的草稿',true);
        const {account,chat,buyer,item} = job;
        busy = true;
        try {
            const result = job.available ? await api('config',{account,item}) : null;
            if (result && !result.pending.some(p => p.id===job.id && p.chat===chat && p.buyer===buyer))
                return note('待办已变化，请重新打开列表',true);
            const url = result?.config.trial_url;
            busy = false;
            modal().hide();
            showSection('online-im');
            await selectChatAccount(account);
            if (chatCurrentCookieId!==account || chatCurrentChatId || input.value.trim()) return;
            const known = chatSessionsCache.find(s => String(s.chat_id).replace(/@goofish$/,'')===chat);
            if (known?.buyer_id && String(known.buyer_id).replace(/@goofish$/,'')!==buyer)
                return showToast('会话买家已变化，请手动核对','warning');
            await selectChatSession({...known,chat_id:chat,buyer_id:buyer,item_id:item});
            if (!url || chatCurrentCookieId!==account || chatCurrentChatId!==chat || chatCurrentToUserId!==buyer ||
                chatCurrentItemId!==item || input.value.trim() || !el('online-im-section').classList.contains('active')) return;
            if (known?.item_id && String(known.item_id)!==item)
                return showToast('会话商品已变化，请核对后再填写链接','warning');
            prefill = '试玩链接：'+url;
            input.value = prefill;
            input.focus();
            showToast('链接已填入，请核对会话后手动发送','info');
        } catch (e) {
            if (el('productKnowledge').classList.contains('show')) note(e.message,true);
            else showToast('请手动打开会话核对','warning');
        } finally { busy = false; }
    }
    document.addEventListener('DOMContentLoaded',() => {
        el('itemsTableBody').addEventListener('click',event => {
            const b=event.target.closest('[data-product-account]');
            if (b) open(b.dataset.productAccount,b.dataset.productItem);
        });
        el('chatKnowledge').onclick = () => open(chatCurrentCookieId,chatCurrentItemId);
        el('addOffer').onclick = () => addOffer();
        el('tryPrice').onclick = tryPrice;
        el('priceQuery').onkeydown = event => {
            if (event.key==='Enter' && !event.isComposing) { event.preventDefault(); tryPrice(); }
        };
        el('knowledgeForm').oninput = changed;
        el('knowledgeForm').onsubmit = save;
        el('addAnswer').onclick = () => add();
        el('trialQueue').onclick = el('knowledgeBack').onclick = el('trialPending').onclick = queue;
        el('productKnowledge').addEventListener('hide.bs.modal',event => {
            if (busy || !discard()) event.preventDefault();
            else ++epoch;
        });
        el('productKnowledge').addEventListener('hidden.bs.modal',reset);
    });
    return {open,allowed,queue,clearPrefill};
})();
