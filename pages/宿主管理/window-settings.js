/* A native session override never edits the account's persona-to-role map. */
"use strict";
window.CompanionWindowSettings = (() => {
  const display = id => id === "[%None]" ? "明确不使用人格" : id === "default" ? "default（默认人格）" : id;
  const rowOf = item => item?.raw?.session_key ? item.raw : null;
  function choices(config, row) {
    const matches = candidate => candidate.bot_id === row.bot_id
      && (!candidate.platform_id || candidate.platform_id === row.platform_id)
      && (!candidate.account_id || candidate.account_id === row.account_id);
    const roles = new Map((config.personas || []).filter(matches).map(item => [item.persona_id, item.role_id]));
    const names = new Set((config.discovered?.personas || []).filter(matches).map(item => item.persona_id).filter(Boolean));
    const options = [{id:"", label:"跟随宿主（恢复继承）"}];
    if (row.persona_override && !names.has(row.persona_override)) {
      options.push({id:row.persona_override, label:display(row.persona_override) + "（已不可用）", disabled:true});
    }
    for (const id of names) {
      const role = roles.get(id);
      const status = role ? ` → ${role}` : "（未归入角色）";
      options.push({id, label:display(id) + status, disabled:row.managed && !role});
    }
    return options;
  }

  function create({root, directory, selection, api, refresh, confirm, errorLabel, locked, reportDraft}) {
    if (!root) return null;
    const select = root.querySelector("select");
    const save = root.querySelector("[data-save-persona]");
    const reload = root.querySelector("[data-reload-persona]");
    const reset = root.querySelector("[data-reset-persona]");
    const message = root.querySelector("[role=status]");
    const summary = root.querySelector("[data-persona-source]");
    const drafts = new Map();
    let active = null;
    let pending = null;

    let lastCount = -1;
    function render() {
      if (lastCount !== drafts.size) {
        lastCount = drafts.size;
        reportDraft?.({dirty:!!lastCount, title:"窗口人格", fields:["已编辑 " + lastCount + " 个窗口"]});
      }
      const item = selection(), row = rowOf(item), config = directory();
      active = row?.session_key || null;
      root.hidden = !row;
      if (!row || !config) return;
      const current = row.persona_override || "";
      const value = drafts.get(active);
      const readable = row.native && row.details_available !== false && Boolean(row.edit_token);
      const source = current ? "窗口指定" : row.persona_pinned ? "固定映射" : "跟随宿主";
      const actual = display(row.persona_id) || "未确定人格";
      summary.textContent = readable ? `${source} · ${actual} → ${item.roleId || "未归入角色"}` : "尚未读取这个窗口的生效人格。";
      const entries = choices(config, row);
      const selected = value?.id ?? current;
      if (!entries.some(option => option.id === selected)) {
        entries.push({id:selected, label:display(selected) + "（请重新选择）", disabled:true});
      }
      select.replaceChildren(...entries.map(({label, id, disabled}) => {
        const option = new Option(label, id);
        option.disabled = !!disabled;
        return option;
      }));
      select.value = selected;
      const stale = value && value.token !== row.edit_token;
      const invalid = select.selectedOptions[0]?.disabled;
      const linked = (config.window_links || []).some(link => link.alias_target_ids?.includes(item.targetId));
      const reason = !row.native ? "此窗口尚未建立 AstrBot 会话。"
        : !readable ? "窗口详情尚未就绪，请重新读取。旧版插件需更新后才能在这里保存。"
        : row.persona_pinned ? "旧版单目标的角色由固定映射决定。"
        : linked ? "此窗口正在使用主窗口的角色。请先核对共享关系。"
        : item.draft ? "账号映射还没保存。请先保存映射或放弃映射草稿。"
        : "";
      select.disabled = Boolean(reason || pending || locked());
      save.disabled = select.disabled || !!invalid || stale || !value || selected === current;
      reload.disabled = Boolean(pending || locked());
      reset.hidden = !value;
      reset.disabled = Boolean(pending);
      message.textContent = pending === active ? "正在核对这个窗口…"
        : reason || (stale ? "保存版本已变化，草稿仍在。核对生效值后请重新选择。" : "")
        || value?.notice || (invalid ? "当前人格已不可用，可切换到已映射人格或恢复继承。" :
          selected !== current ? `待保存 · ${select.selectedOptions[0]?.textContent}，只影响此窗口。`
            : "切换只影响这个窗口的新消息，不重置对话或转移历史。");
      message.classList.toggle("is-error", Boolean(stale || value?.error));
    }

    async function commit() {
      const row = rowOf(selection()), key = active, draft = drafts.get(key);
      if (!row || !draft || pending || save.disabled || key !== row.session_key || draft.token !== row.edit_token) return;
      const title = selection().label;
      const requested = select.selectedOptions[0]?.textContent;
      const confirmed = await confirm({
        title: draft.id ? "切换此窗口的人格？" : "恢复此窗口的继承？",
        message: `${selection().accountLabel} · ${title}。仅修改这个窗口，其他窗口和历史记录保持原样。`,
        details: [{title:"生效范围", fields:[summary.textContent, `更改为 ${requested}`]}],
        confirmText:"确认保存", cancelText:"继续编辑",
      });
      if (!confirmed || pending || locked() || active !== key || drafts.get(key) !== draft
          || rowOf(selection())?.edit_token !== draft.token) return;
      pending = key;
      render();
      let saved = false;
      try {
        await api("POST", "accounts/session", {session_key:key, persona_id:draft.id, edit_token:draft.token});
        saved = true;
        const data = await refresh();
        const updated = data?.discovered?.targets?.find(entry => entry.session_key === key);
        if (updated?.details_available !== false && updated?.edit_token && (updated.persona_override || "") === draft.id) {
          drafts.delete(key);
          if (active === key) message.textContent = "已保存并核对。";
        } else {
          draft.notice = "已保存，正在等待最新目录。请重新读取确认。";
        }
      } catch (error) {
        draft.error = true;
        draft.notice = saved ? "已保存，暂未读回最新目录。请重新读取核对。" : errorLabel(error);
      } finally {
        pending = null;
        render();
        if (active === key && !drafts.has(key)) {
          message.textContent = "已保存并核对，新消息会使用上方人格。";
          select.focus({preventScroll:true});
        }
      }
    }
    select.addEventListener("change", () => {
      const row = rowOf(selection());
      if (select.disabled || !row || row.session_key !== active) return;
      if (select.value === (row.persona_override || "")) drafts.delete(active);
      else drafts.set(active, {id:select.value, token:row.edit_token});
      render();
    });
    reset.addEventListener("click", () => { if (!pending) {drafts.delete(active); render();} });
    save.addEventListener("click", () => void commit());
    reload.addEventListener("click", async () => {
      if (pending || !active) return;
      const key = pending = active;
      render();
      let error = "";
      try {
        const data = await refresh();
        const updated = data?.discovered?.targets?.find(item => item.session_key === key);
        if (updated?.edit_token && drafts.get(key)?.id === (updated.persona_override || "")) drafts.delete(key);
      } catch (failure) { error = errorLabel(failure); }
      finally {
        pending = null;
        render();
        if (active === key && error) message.textContent = error;
      }
    });
    return {
      render,
      async save() {
        if (pending || drafts.size !== 1 || !drafts.has(active)) return {error:"请回到对应的会话窗口逐项保存。"};
        await commit();
        return !drafts.size || {error:"窗口人格尚未保存，请核对所选窗口。"};
      },
      discard() {
        if (pending) return {error:"请先等待窗口设置保存完成。"};
        drafts.clear();
        render();
        return true;
      },
    };
  }
  const lists = {
    targets: {name:"私聊目标", source:"sessions", id:"participant_id"},
    group_targets: {name:"群聊目标", source:"groups", id:"group_id"},
    personas: {name:"人格映射", source:"personas", id:"persona_id"},
  };
  function locate(key, {title, directory, snapshot, select, current}) {
    const result = document.getElementById("window-binding-result");
    if (!result || !directory) return null;
    result.hidden = true;
    result.replaceChildren();
    const mark = (node, state="editor") => {
      if (!node) return null;
      node.dataset.searchKey = key;
      node.dataset.windowState = state;
      return node;
    };
    const note = text => {
      const line = document.createElement("p");
      line.textContent = text;
      line.setAttribute("role","note");
      result.append(line);
    };
    const action = (text, hint, id, state="prerequisite") => {
      result.hidden = false;
      note(`${title || key} · ${hint}`);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button button-quiet";
      button.textContent = text;
      button.addEventListener("click", () => {
        const destination = document.getElementById(id);
        if (destination) {
          if (window.CompanionWorkspaceReveal) window.CompanionWorkspaceReveal(destination);
          else {
            destination.scrollIntoView({block:"center"});
            destination.tabIndex = -1;
            destination.focus({preventScroll:true});
          }
        }
      });
      result.append(button);
      return mark(button, state);
    };
    const editor = (control, label) => {
      result.hidden = false;
      const caption = document.createElement("label");
      caption.textContent = label;
      caption.append(control);
      result.append(caption);
      return control;
    };
    const readonly = (value, reason) => {
      const control = editor(document.createElement(Array.isArray(value) ? "textarea" : "input"), title || key);
      control.readOnly = true;
      control.value = Array.isArray(value) ? value.join("\n") : String(value ?? "");
      note(reason);
      return mark(control, "readonly");
    };
    if (["model.provider_id","model.fallback_provider_id","model.fallback_provider_ids"].includes(key)) {
      const node = document.getElementById(key === "model.provider_id" ? "shared-model-provider" : "shared-model-fallback");
      return mark(node, node?.disabled ? "prerequisite" : "editor");
    }
    if (key === "session.persona_id") {
      const choices = (snapshot?.sessions || []).filter(item => item.raw.native && item.targetId === current?.target_id
        && item.raw.bot_id === current?.bot_id && item.raw.details_available !== false);
      if (choices.length === 1) {
        select(choices[0].key);
        const node = document.getElementById("session-persona-choice");
        return mark(node,node?.disabled ? "prerequisite" : "editor");
      }
      return action("查看会话窗口", "请先选择一个已建立的具体窗口，再调整该窗口的人格。", "topology-sessions");
    }
    if (/^(staging|target)\./.test(key)) {
      const retired = key.endsWith("delivery_mode");
      return action(retired ? "查看运行状态" : "查看当前角色映射",
        retired ? "旧版投递字段已停止使用，投递方式由当前平台决定。" : "旧版单目标字段仅供迁移，当前版本使用账号与人格映射。",
        retired ? "runtime-state" : "edit-accounts", "legacy");
    }
    if (key === "multi_host.enabled") {
      return readonly(directory.enabled ? "已启用" : "未启用", "这是安装级接管状态。保存角色映射后，状态会随配置更新。");
    }
    if (key === "multi_host.installation_id") {
      return readonly(directory.binding_details?.installation_id, "安装 ID 用于定位当前记忆和身份数据，初始化后固定。");
    }
    if (key === "multi_host.capabilities") {
      return readonly(directory.binding_details?.capabilities || [], "安装级能力清单只读。要核对某位成员的具体授权，请到用户详情查看。");
    }
    if (["multi_host.delivery_mode", "multi_host.group_delivery_mode"].includes(key)) {
      return action("查看运行状态", "旧版字段已停止使用，按实际连接和会话类型投递。", "runtime-state", "legacy");
    }
    const match = /^multi_host\.(targets|group_targets|personas)(?:\[(\d+)\]|\.templates\.\w+)?(?:\.(\w+))?$/.exec(key);
    if (!match) return undefined;
    const [,kind,index,field] = match;
    const spec = lists[kind], source = directory.binding_details || {};
    const rows = source[spec.source] || directory[spec.source] || [];
    const mapped = kind === "personas";
    if (!rows.length || (index !== undefined && !rows[Number(index)])) {
      return action(mapped ? "查看人格映射" : "查看会话窗口", "没有找到对应条目。请先核对当前窗口及其角色映射。",
        mapped ? "edit-accounts" : "topology-sessions");
    }
    const chooser = editor(document.createElement("select"), spec.name);
    chooser.add(new Option("请选择要核对的条目", ""));
    for (const [i,row] of rows.entries()) {
      const description = mapped ? `${row.bot_id} · ${display(row.persona_id)} → ${row.role_id}`
        : `${row.platform_id} · ${row.account_id} · ${row[spec.id] === "*" ? "全部窗口" : row[spec.id]}`;
      chooser.add(new Option(`${i+1} · ${description}`, String(i)));
    }
    const initial = index !== undefined ? Number(index) : rows.findIndex(row => mapped
      ? row.bot_id === current?.bot_id && row.role_id === current?.role_id : row.target_id === current?.target_id);
    chooser.value = initial >= 0 && (index !== undefined || !mapped ||
      rows.filter(row=>row.bot_id===current?.bot_id && row.role_id===current?.role_id).length===1)
      ? String(initial) : rows.length === 1 ? "0" : "";
    const reveal = () => {
      while (result.childElementCount > 1) result.lastElementChild.remove();
      const item = rows[chooser.value];
      if (!item) {
        note(field ? `请先选择要查看“${title || field}”的条目。` : "此列表按已保存的配置顺序显示。");
        return mark(chooser, field ? "prerequisite" : "editor");
      }
      if (mapped) {
        const input = [...document.querySelectorAll("#edit-accounts [data-persona-choice]:checked")].find(control =>
          control.dataset.botId === item.bot_id && control.dataset.personaId === item.persona_id);
        if (input && field && field !== "bot_id") {
          const node = field === "role_id" ? input.closest(".role-binding-card")?.querySelector("[data-role-id]") : input;
          if (node && !node.closest("[hidden]")) return mark(node);
        }
      }
      if (kind === "group_targets" && field === "group_id") {
        const toggle = [...document.querySelectorAll("#group-target-list input")].find(input =>
          ["platform_id", "account_id", "bot_id", "group_id"].every(name =>
            input.dataset[name.replace(/_([a-z])/g, (_, ch) => ch.toUpperCase())] === item[name]));
        if (toggle && !toggle.closest("[hidden]")) return mark(toggle, toggle.disabled ? "prerequisite" : "editor");
      }
      if (!field) return mark(chooser);
      return readonly(item[field], mapped
        ? "此处核对已保存的映射。要更改归属，请在对应账号下编辑角色。"
        : "窗口标识由平台和登录账号共同确定。此处只读，切换人格请在下方会话窗口详情中操作。");
    };
    chooser.addEventListener("change", () => {
      const destination = reveal();
      if (destination && destination !== chooser) destination.focus();
    });
    return reveal();
  }
  return {create, choices, locate};
})();
