// 使用原有后台会话。页面只接收规格、卡券名称和可用数量。
window.skuDeliveryUI = (() => {
    const el = id => document.getElementById(id);
    const allowed = () => ['items','cards','delivery'].every(f => window.hasFeature?.(f));
    const modes = {auto:'付款后发货', after_receipt:'收货后发券', manual_only:'仅手动', external_only:'仅外部授权'};
    let items = [], selected = null, data = null, epoch = 0, dirty = false, saving = false;
    const node = (tag, classes, text) => {
        const n = document.createElement(tag);
        n.className = classes;
        if (text !== undefined) n.textContent = text;
        return n;
    };
    const key = specs => JSON.stringify(specs.map(p => [p.name.trim(),p.value.trim()]).sort());
    const label = specs => specs.map(p => p.name+' · '+p.value).join(' / ');
    function feedback(text='', error=false) {
        el('skuFeedback').className = 'small me-auto text-break '+(error?'text-danger':'text-success');
        el('skuFeedback').textContent = text;
    }
    async function api(path, method='GET', body) {
        const query = path === 'items' ? '' : '?' + new URLSearchParams({account:selected.account,item:selected.item});
        const response = await fetch(apiBase+'/api/sku-delivery/'+path+query,{
            method,cache:'no-store',headers:{Authorization:'Bearer '+getAuthToken(),'Content-Type':'application/json'},
            body:body ? JSON.stringify(body) : undefined
        });
        const result = await response.json();
        if (!response.ok) {
            const why = result.detail;
            throw new Error(typeof why==='string' ? why : '请检查重复的规格、卡券和预警数量');
        }
        return result;
    }
    async function refresh() {
        const panel = el('skuLauncher');
        panel.hidden = !allowed();
        if (panel.hidden) return;
        try {
            const list = await api('items');
            const alerts = list.filter(i => i.alerts).length;
            el('skuSummary').textContent = list.filter(i => i.active).length+' 件商品启用严格匹配 · '+
                (alerts ? alerts+' 件有库存预警或近期拦截，点击查看' : '按规格选择卡券，支持模拟发货和库存预警');
            el('skuSummary').className = alerts ? 'text-danger small' : 'text-muted small';
        } catch {
            el('skuSummary').textContent='暂时无法加载统计，可点击配置重试';
        }
    }
    function fields(box,specs=[],prefix='') {
        const inputs = [];
        ['规格名','规格值','第二规格名','第二规格值'].forEach((title,i) => {
            const col=node('div','col-6 col-lg-3');
            const input=node('input','form-control form-control-sm');
            input.placeholder=title+(i>1?'（选填）':'');
            input.setAttribute('aria-label',prefix+title);
            input.maxLength=i%2?150:60;
            input.value=specs[Math.floor(i/2)]?.[i%2?'value':'name'] || '';
            col.append(input);
            box.append(col);
            inputs.push(input);
        });
        return () => {
            const [a,b,c,d]=inputs.map(n=>n.value.trim());
            if (!a && !b && !c && !d) return [];
            if (!a || !b || (!!c!==!!d)) throw new Error('请完整填写规格名称和对应的值');
            return [{name:a,value:b},...(c?[{name:c,value:d}]:[])];
        };
    }
    function policy() {
        el('skuPolicy').textContent=el('skuActive').checked ?
            '保存后自动开启商品多规格。只用当前账号、商品 ID 和完整规格选券，区分大小写。未命中将拦截并提醒，普通规则不兜底。' :
            '原发货规则生效。勾选后保存才能使用下方绑定。关闭严格匹配会保留绑定和商品多规格开关。';
    }
    function count() {
        const rows=el('skuRows').children;
        el('skuCount').textContent=Array.from(rows).filter(r=>r.querySelector('select').value).length+' / '+rows.length+' 已选';
    }
    function changed() {
        dirty=true;
        feedback();
        count();
        policy();
        el('skuResult').textContent='';
        for(const n of el('skuRows').querySelectorAll('[role=status]')) n.textContent='';
    }
    function add(row={},edit=false) {
        const wrap=node('div','border rounded-3 p-3 mb-2');
        const top=node('div','d-flex flex-wrap gap-2 align-items-center mb-2');
        const specName=node('span','fw-semibold text-break me-auto',edit?'自定义规格':label(row.specs));
        top.append(specName,node('span','badge bg-light text-dark border',row.source || '已绑定'));
        const remove=node('button','btn btn-link text-danger btn-sm p-0','移除');
        remove.type='button';
        remove.onclick=()=>{wrap.remove(); changed();};
        top.append(remove);
        wrap.append(top);
        const props=node('div','row g-2 mb-2');
        const read=edit ? fields(props,row.specs,'绑定') : ()=>row.specs;
        if (edit) wrap.append(props);
        const line=node('div','row g-2 align-items-end');
        function control(title,field,cols) {
            const col=node('label',cols);
            field.setAttribute('aria-label',title);
            col.append(node('span','small text-muted d-block mb-1',title),field);
            line.append(col);
        }
        const choice=node('select','form-select form-select-sm');
        const trigger=node('select','form-select form-select-sm');
        const limit=node('input','form-control form-control-sm');
        Object.assign(limit,{type:'number',min:0,max:999999,step:1,value:row.threshold??3,required:true});
        const stock=node('span','small');
        const test=node('button','btn btn-sm btn-outline-primary w-100 text-nowrap','模拟付款');
        test.type='button';
        const out=node('div','small text-break mt-1');
        out.setAttribute('role','status');
        function options(full) {
            const current=choice.value || (!choice.options.length && row.card_id) || '';
            choice.replaceChildren(new Option('请选择卡券',''));
            let specs;
            try { specs=read(); } catch { specs=[]; }
            for (const c of data.cards) {
                if (!full && c.id!==Number(current)) continue;
                const mismatch=c.specs.length && specs.length && key(specs)!==key(c.specs);
                const disabled=!c.enabled || !c.valid || mismatch;
                if (disabled && c.id!==Number(current)) continue;
                const hint=c.specs.length?' · '+label(c.specs):'';
                const info=c.stock===null?'':' · 余 '+c.stock;
                const opt=new Option(c.name+' #'+c.id+hint+info+(disabled?'（不可用）':''),c.id);
                opt.disabled=!!disabled;
                choice.add(opt);
            }
            if (current && !data.cards.some(c=>c.id===Number(current))) choice.add(new Option('原卡券已删除，请重选',current));
            choice.value=current;
        }
        options(data.cards.length<100);
        choice.onfocus=()=>options(true);
        choice.onpointerdown=()=>{if (document.activeElement!==choice) options(true);};
        props.onchange=()=>options(true);
        Object.entries(modes).forEach(([v,t])=>trigger.add(new Option(t,v)));
        trigger.value=row.trigger || 'auto';
        function inventory() {
            const c=data.cards.find(c=>c.id===Number(choice.value));
            const n=c?.stock;
            const low=n!=null && n<=Number(limit.value);
            stock.className='small '+(low?'text-danger fw-semibold':'text-muted');
            stock.textContent=n==null?(c?'不计库存':'未选择'):('余 '+n+' 份'+(low?' · 需补货':''));
            limit.disabled=n==null;
        }
        choice.onchange=limit.oninput=inventory;
        inventory();
        control('对应卡券',choice,'col-12 col-lg-4');
        control('触发方式',trigger,'col-6 col-lg-2');
        control('预警线（份）',limit,'col-6 col-lg-2');
        const state=node('div','col-6 col-lg-2 pb-1');
        state.append(stock);
        const action=node('div','col-6 col-lg-2');
        action.append(test);
        line.append(state,action);
        const timing=node('div','small text-warning-emphasis mt-2',receiptDeliveryHint);
        const showTiming=()=>{timing.hidden=trigger.value!=='after_receipt';};
        trigger.addEventListener('change',showTiming);
        showTiming();
        wrap.append(line,timing,out);
        wrap.mapping=()=>{
            if (!choice.value) return null;
            if (!limit.disabled && !limit.reportValidity()) throw new Error('请检查库存预警线');
            const specs=read();
            if (!specs.length) throw new Error('绑定卡券前请填写规格');
            return {specs,card_id:Number(choice.value),threshold:Number(limit.value),trigger:trigger.value};
        };
        test.onclick=()=>simulate(read,out,'auto');
        el('skuRows').append(wrap);
        if(edit) {
            changed();
            props.querySelector('input').focus();
        }
    }
    function config() {
        const rows=Array.from(el('skuRows').children,r=>r.mapping()).filter(Boolean);
        if (new Set(rows.map(r=>key(r.specs))).size!==rows.length) throw new Error('存在重复 SKU，请保留一条绑定');
        if (el('skuActive').checked && !rows.length) throw new Error('请至少选择一张卡券');
        return {active:el('skuActive').checked,version:data.config.version,rows};
    }
    async function simulate(read,out,trigger) {
        const run=epoch;
        try {
            const trial={config:config(),specs:read(),trigger};
            if (!trial.config.active) throw new Error('请先勾选严格匹配，即可模拟尚未保存的绑定');
            const result=await api('simulate','POST',trial);
            if(run!==epoch || JSON.stringify(trial.config)!==JSON.stringify(config()) ||
                key(trial.specs)!==key(read()) || (out===el('skuResult') && trigger!==el('skuTestMode').value)) return;
            out.className='small text-break mt-1 '+(result.ok?'text-success':'text-danger');
            out.textContent=result.ok?'模拟命中 · '+result.card.name+' #'+result.card.id+(result.trigger==='after_receipt'?' · '+result.reason:'')+' · 未实际发货':'将拦截 · '+result.reason;
        } catch(e) {if(run===epoch) feedback(e.message,true);}
    }
    function render() {
        const cfg=data.config;
        el('skuActive').checked=cfg.active;
        policy();
        el('skuRows').replaceChildren();
        const saved=new Set(cfg.rows.map(r=>key(r.specs)));
        cfg.rows.forEach(r=>add(r));
        data.suggestions.filter(s=>!saved.has(key(s.specs))).forEach(r=>add(r));
        count();
        el('skuStatus').textContent=el('skuRows').childElementCount ?
            '请核对规格，历史订单和发布素材可能与当前商品不同。' : '暂无可读取的规格，请同步商品详情或手动添加。';
        el('skuNotice').textContent='批量数据每分钟检查一次，余量小于或等于预警线时提醒。0 表示用尽时提醒。多行选同一张卡券会共享库存。'+
            (data.notifications?'提醒通过账号已有通知渠道发送。':'当前仅有后台提示，推送需开通通知权限并配置账号通知渠道。');
        const alerts=el('skuAlerts');
        alerts.hidden=!data.alerts.length;
        alerts.replaceChildren(node('strong','','库存提醒与近 7 天的拦截'));
        for(const entry of data.alerts) alerts.append(node('div','text-break',new Date(entry.created*1000).toLocaleString()+' · '+entry.message));
        el('skuManual').open=false;
        el('skuSample').replaceChildren();
        const read=fields(el('skuSample'),[],'模拟');
        el('skuResult').textContent='';
        el('skuTry').onclick=()=>simulate(read,el('skuResult'),el('skuTestMode').value);
        el('skuContent').hidden=false;
        el('skuSave').disabled=false;
        dirty=false;
    }
    async function select(product) {
        const run=++epoch;
        selected=product;
        data=null;
        dirty=false;
        feedback();
        el('skuContent').hidden=true;
        el('skuSave').disabled=true;
        if (!product) {el('skuStatus').textContent='请选择要配置的商品';return;}
        el('skuProduct').value=items.indexOf(product);
        el('skuStatus').textContent='正在读取规格…';
        try {
            const details=await api('config');
            if (run!==epoch) return;
            data=details;
            render();
        } catch(e) {if(run===epoch) el('skuStatus').textContent=e.message;}
    }
    function filter() {
        const q=el('skuFilter').value.toLowerCase().trim();
        const list=el('skuProduct');
        list.replaceChildren(new Option('请选择商品',''));
        items.forEach((p,i)=>{
            const text=[p.account,p.title,p.item].join(' · ');
            if (!text.toLowerCase().includes(q) && p!==selected) return;
            list.add(new Option((p.alerts?'⚠ ':'')+(p.active?'[严格] ':'')+(!p.listed?'[非在售] ':'')+text,i));
        });
        list.value=selected?items.indexOf(selected):'';
    }
    async function open(account,item) {
        if (!allowed()) return;
        const run=++epoch;
        selected=null;
        el('skuFilter').value='';
        el('skuProduct').replaceChildren();
        el('skuSave').disabled=true;
        el('skuContent').hidden=true;
        el('skuStatus').textContent='正在加载商品…';
        feedback();
        bootstrap.Modal.getOrCreateInstance(el('skuDelivery')).show();
        try {
            const list=await api('items');
            if(run!==epoch) return;
            items=list;
            filter();
            if(!items.length) {el('skuStatus').textContent='请先在商品管理中同步商品';return;}
            await select(account ? items.find(p=>p.account===account && p.item===item) : items[0]);
        } catch(e) {if(run===epoch) el('skuStatus').textContent=e.message;}
    }
    async function save() {
        if (!data || saving) return;
        try {
            const payload=config();
            if (payload.active && payload.rows.some(row=>row.trigger==='after_receipt') && !confirmReceiptDelivery()) return;
            if (payload.active && payload.rows.length<el('skuRows').children.length &&
                !confirm('有规格尚未选择卡券。未绑定的规格将拦截发货，确认保存？')) return;
            if (data.config.active && !payload.active && !confirm('关闭后将恢复原发货规则，可能命中普通卡券。确认关闭？')) return;
            saving=true;
            el('skuSave').disabled=true;
            el('skuContent').inert=true;
            el('skuProduct').disabled=el('skuFilter').disabled=true;
            const saved=await api('config','PUT',payload);
            selected.active=saved.active;
            filter();
            data.config=saved;
            render();
            feedback(saved.active?'已保存，严格匹配已生效':'已保存，当前沿用原发货规则');
            refresh();
            if (document.querySelector('#items-section.active') && typeof loadItems==='function') loadItems();
        } catch(e) {feedback(e.message,true);}
        finally {
            saving=false;
            el('skuContent').inert=false;
            el('skuSave').disabled=el('skuProduct').disabled=el('skuFilter').disabled=false;
        }
    }
    document.addEventListener('DOMContentLoaded',()=>{
        el('skuOpen').onclick=()=>open();
        el('skuFilter').oninput=filter;
        el('skuProduct').onchange=evt=>{
            if(dirty && !confirm('切换商品会放弃未保存的修改，继续吗？')) {filter();return;}
            select(items[evt.target.value]);
        };
        el('skuActive').onchange=changed;
        el('skuRows').oninput=changed;
        el('skuRows').onchange=changed;
        el('skuSample').oninput=el('skuTestMode').onchange=()=>{el('skuResult').textContent='';};
        el('skuSave').onclick=save;
        el('skuAdd').onclick=()=>add({source:'手动'},true);
        el('skuDelivery').addEventListener('hide.bs.modal',e=>{
            if(saving || (dirty && !confirm('放弃未保存的 SKU 修改？'))) e.preventDefault();
        });
        el('skuDelivery').addEventListener('hidden.bs.modal',()=>{
            epoch++;
            selected=data=null;
            items=[];
            el('skuRows').replaceChildren();
            el('skuAlerts').replaceChildren();
            el('skuProduct').replaceChildren();
        });
        document.addEventListener('click',e=>{
            const button=e.target.closest('[data-sku-account]');
            if(button) open(button.dataset.skuAccount,button.dataset.skuItem);
        });
    });
    setInterval(()=>{
        if (!document.hidden && document.querySelector('#auto-delivery-section.active')) refresh();
    },60000);
    return {open,refresh,allowed};
})();
