"use strict";
/* SkinCare AI: шесть разделов, одна цепочка данных Подбор → Косметичка → Дневник → Прогресс. */

// ---------------------------------------------------------------- общее
const $ = (sel, root = document) => root.querySelector(sel);
const calm = matchMedia("(prefers-reduced-motion: reduce)");

function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "style") node.style.cssText = v;
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) if (c != null && c !== false) node.append(c.nodeType ? c : String(c));
  return node;
}
const btn = (text, cls, onclick, extra = {}) => h("button", {type: "button", class: cls, onclick, ...extra}, text);

// идентификатор профиля живёт только в этом браузере
const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");
let pid = null;
try { pid = localStorage.getItem("profileId"); } catch (e) { /* хранилище недоступно */ }
if (!pid) { pid = newId(); try { localStorage.setItem("profileId", pid); } catch (e) { /* без сохранения */ } }

const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const today = () => iso(new Date());
const parse = s => { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); };
const shift = (s, n) => { const d = parse(s); d.setDate(d.getDate() + n); return iso(d); };
const mondayOf = s => { const d = parse(s); d.setDate(d.getDate() - ((d.getDay() + 6) % 7)); return iso(d); };
const WEEKDAY = ["воскресенье", "понедельник", "вторник", "среда", "четверг", "пятница", "суббота"];
const MONTH = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const longDate = s => { const d = parse(s); const w = WEEKDAY[d.getDay()]; return `${w[0].toUpperCase()}${w.slice(1)}, ${d.getDate()} ${MONTH[d.getMonth()]}`; };
const WD = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];
const shortDate = s => { const d = parse(s); return `${WD[d.getDay()]}, ${d.getDate()} ${MONTH[d.getMonth()]}`; };
const CHANGE_ICON = {added: "＋", blocked: "!", duplicate: "＝", removed: "−", moved: "↔"};
const changeList = changes => h("ul", {class: "moves"}, changes.map(c => h("li", {class: "change " + c.kind}, h("b", {"aria-hidden": "true"}, CHANGE_ICON[c.kind] || "·"), h("span", {}, c.text))));

// Асинхронность: у запроса может быть ключ. Новый запрос с тем же ключом отменяет предыдущий
// (AbortController), а ответ, пришедший после отмены, не применяется: ошибка AbortError молча игнорируется.
// Ключи с префиксом "view:" отменяются при переходе на другую вкладку.
const inflight = new Map();
async function api(path, {method = "GET", body, query, key} = {}) {
  const url = new URL("/api" + path, location.origin);
  for (const [k, v] of Object.entries(query || {})) if (v != null) url.searchParams.set(k, v);
  let ctrl = null;
  if (key) { inflight.get(key)?.abort(); ctrl = new AbortController(); inflight.set(key, ctrl); }
  let res;
  try {
    res = await fetch(url, {method, signal: ctrl?.signal, headers: body ? {"Content-Type": "application/json"} : {}, body: body && JSON.stringify(body)});
  } catch (e) {
    if (e.name === "AbortError") throw e;
    throw new Error("Нет связи с сервером. Проверьте, что он запущен.");
  } finally { if (key && inflight.get(key) === ctrl && !ctrl.signal.aborted) inflight.delete(key); }
  let data = null;
  try { data = await res.json(); } catch (e) { /* пустой ответ */ }
  if (ctrl?.signal.aborted) { const e = new Error("отменено"); e.name = "AbortError"; throw e; }
  if (!res.ok) throw new Error(data && typeof data.detail === "string" ? data.detail : "Не получилось. Попробуйте ещё раз.");
  return data;
}
const abortViews = () => { for (const [k, c] of inflight) if (k.startsWith("view:")) { c.abort(); inflight.delete(k); } };
// Изменения одного ресурса (PATCH средства) идут строго по очереди: ответ на старое изменение не затрёт новое.
const queues = new Map();
const serial = (name, task) => { const next = (queues.get(name) || Promise.resolve()).catch(() => {}).then(task); queues.set(name, next); return next; };

function toast(text, kind = "") {
  const node = h("div", {class: "toast " + kind}, text);
  $("#toasts").append(node);
  setTimeout(() => node.remove(), kind === "warn" ? 7000 : 4000);
}
const fail = e => { if (e.name !== "AbortError") toast(e.message, "warn"); };

function bubbles(field, count = 9) {
  if (calm.matches || field.childElementCount) return;
  for (let i = 0; i < count; i++) {
    const size = 6 + Math.random() * 22;
    field.append(h("i", {style: `left:${Math.random() * 100}%;width:${size}px;height:${size}px;--t:${6 + Math.random() * 3}s;--d:${-Math.random() * 8}s;--x:${(Math.random() - .5) * 40}px`}));
  }
}

// ---------------------------------------------------------------- баночка
const BODY = {tube: [12, 11, 24, 64], bottle: [11, 15, 26, 60], dropper: [12, 25, 24, 50], jar: [7, 49, 34, 26], wide: [4, 55, 40, 20], pump: [13, 21, 24, 54]};
const CAPS = {
  tube: '<rect class="jc" x="17" y="2" width="14" height="10" rx="3"/>',
  bottle: '<rect class="jc" x="18" y="4" width="12" height="12" rx="3"/>',
  dropper: '<rect class="jc" x="21" y="1" width="6" height="18" rx="3"/><rect class="jc" x="17" y="18" width="14" height="8" rx="2"/>',
  jar: '<rect class="jc" x="5" y="40" width="38" height="10" rx="3"/>',
  wide: '<rect class="jc" x="2" y="47" width="44" height="9" rx="3"/>',
  pump: '<rect class="jc" x="22" y="2" width="14" height="5" rx="2"/><rect class="jc" x="25" y="6" width="5" height="9"/><rect class="jc" x="18" y="14" width="13" height="8" rx="2"/>'};
const SHAPE_OF = {cleanser: "tube", toner: "bottle", serum: "dropper", moisturizer: "jar", mask: "wide", sunscreen: "pump"};
function jarSvg(shape) {
  const [x, y, w, hh] = BODY[shape] || BODY.bottle;
  const lh = Math.max(5, hh * .2);
  return `<svg viewBox="0 0 48 78" aria-hidden="true">${CAPS[shape] || CAPS.bottle}<rect class="jb" x="${x}" y="${y}" width="${w}" height="${hh}" rx="${Math.min(11, w / 3)}"/>` +
    `<rect class="jg" x="${x + 3}" y="${y + 5}" width="3" height="${Math.max(4, hh - 12)}" rx="1.5"/>` +
    `<rect class="jl" x="${x + 5}" y="${y + hh * .4}" width="${w - 10}" height="${lh}" rx="${lh / 2}"/>` +
    `<line class="js" x1="4" y1="74" x2="44" y2="6"/></svg>`;
}
const STATE_RU = {planned: "в плане", done: "нанесено", missed: "пропущено", future: "запланировано", conflict: "конфликт", paused: "на паузе"};
function jar({shape, color, name, label, meta, num, state, size = "", active, pressed, onclick, extra = {}}) {
  const node = h("button", {type: "button", class: `jar c-${color || "blue"} ${size} ${state || ""} ${active ? "active-group" : ""}`,
    "aria-label": label + (state ? `, ${STATE_RU[state]}` : ""), "aria-pressed": pressed == null ? null : String(pressed), onclick, ...extra},
    num != null ? h("span", {class: "num"}, num) : null);
  node.insertAdjacentHTML("beforeend", jarSvg(shape));
  node.append(h("span", {class: "check", "aria-hidden": "true"}, state === "done" ? "✓" : ""), h("span", {class: "name"}, name));
  if (meta) node.append(h("span", {class: "meta"}, meta));
  return node;
}

// ---------------------------------------------------------------- профиль, опрос, меню
let profile = null;
const SKIN = [["oily", "Жирная"], ["combination", "Комбинированная"], ["normal", "Нормальная"], ["dry", "Сухая"]];
const SENS = [[1, "Низкая", "редко реагирует"], [2, "Средняя", "иногда краснеет или щиплет"], [3, "Высокая", "часто реагирует на новое"]];
const CONCERNS = [["acne", "Высыпания и постакне"], ["pores", "Расширенные поры"], ["pigmentation", "Пигментация"], ["redness", "Покраснение"],
  ["dehydration", "Обезвоживание"], ["aging", "Морщины"], ["barrier", "Повреждённый барьер"]];
const AVOID = [["fragrance", "Отдушки"], ["essential_oil", "Эфирные масла"], ["alcohol_denat", "Спирт"], ["oil", "Масла"],
  ["silicone", "Силиконы"], ["sulfate", "Сульфаты"], ["acid", "Кислоты"], ["retinoid", "Ретиноиды"]];

async function loadProfile() {
  try { profile = await api(`/profile/${pid}`); } catch (e) { profile = {onboarded: true, summary: ""}; }
  $("#menuSummary").textContent = profile.skin_type ? profile.summary : "Профиль не заполнен: пройдите короткий опрос.";
  return profile;
}

const dialog = $("#dialog");
function openDialog(title, body, foot) {
  const box = $("#dialogBody");
  box.replaceChildren(h("h2", {id: "dialogTitle"}, title), ...[body].flat(Infinity).filter(Boolean), h("div", {class: "foot"}, foot || []));
  if (!dialog.open) dialog.showModal();
}
const closeDialog = () => dialog.open && dialog.close();
dialog.addEventListener("click", e => { if (e.target === dialog) closeDialog(); });

function choiceChips(options, selected, multi, onChange) {
  const box = h("div", {class: "chips"});
  options.forEach(([value, label]) => box.append(btn(label, "chip", e => {
    if (multi) selected.has(value) ? selected.delete(value) : selected.add(value);
    else { selected.clear(); selected.add(value); }
    box.querySelectorAll("button").forEach((b, i) => b.setAttribute("aria-pressed", String(selected.has(options[i][0]))));
    onChange && onChange();
  }, {"aria-pressed": String(selected.has(value))})));
  return box;
}

function onboarding() {
  const answers = {
    skin: new Set(profile && profile.skin_type ? [profile.skin_type] : []),
    sens: new Set(profile && profile.sensitivity ? [profile.sensitivity] : []),
    concerns: new Set((profile && profile.concerns) || []),
    avoid: new Set((profile && profile.avoid_groups) || []),
    extra: ((profile && profile.avoid_ingredients) || []).join(", "),
  };
  const steps = [
    ["Какая у вас кожа?", () => choiceChips(SKIN, answers.skin, false)],
    ["Насколько она чувствительная?", () => choiceChips(SENS.map(([v, l, d]) => [v, `${l} — ${d}`]), answers.sens, false)],
    ["Что беспокоит?", () => [h("p", {class: "muted small"}, "Можно выбрать несколько или пропустить."), choiceChips(CONCERNS, answers.concerns, true)]],
    ["Что вам не подходит?", () => {
      const input = h("input", {class: "input", value: answers.extra, placeholder: "Другие ингредиенты через запятую", "aria-label": "Другие ингредиенты",
        oninput: e => { answers.extra = e.target.value; }});
      return [choiceChips(AVOID, answers.avoid, true), input];
    }],
  ];
  let n = 0;
  const save = async skip => {
    const body = skip ? {onboarded: true, ...(profile && profile.skin_type ? {skin_type: profile.skin_type, sensitivity: profile.sensitivity,
      concerns: profile.concerns, avoid_groups: profile.avoid_groups, avoid_ingredients: profile.avoid_ingredients} : {})} : {
      skin_type: [...answers.skin][0] || null, sensitivity: [...answers.sens][0] || null, concerns: [...answers.concerns],
      avoid_groups: [...answers.avoid], avoid_ingredients: answers.extra.split(",").map(s => s.trim()).filter(Boolean), onboarded: true};
    try {
      profile = await api(`/profile/${pid}`, {method: "PUT", body});
      await loadProfile();
      closeDialog();
      if (!skip) toast("Профиль сохранён: подбор, анализ и дневник учитывают его.");
      if (location.hash.startsWith("#/onboarding")) location.hash = "#/";
      refreshStatus();
      route();
    } catch (e) { fail(e); }
  };
  const draw = () => {
    const dots = h("div", {class: "dots", "aria-hidden": "true"}, steps.map((_, i) => h("i", {class: i <= n ? "on" : ""})));
    openDialog(steps[n][0], [dots, h("p", {class: "muted small"}, `Шаг ${n + 1} из ${steps.length}. Ответы можно изменить в меню профиля.`), steps[n][1]()], [
      btn("Пропустить", "pill quiet", () => save(true)),
      n ? btn("Назад", "pill", () => { n--; draw(); }) : null,
      n < steps.length - 1 ? btn("Далее", "pill primary", () => { n++; draw(); }) : btn("Готово", "pill primary", () => save(false))]);
  };
  draw();
}

const menu = $("#menu"), avatar = $("#avatar");
avatar.addEventListener("click", () => {
  const open = menu.hidden;
  menu.hidden = !open; avatar.setAttribute("aria-expanded", String(open));
});
document.addEventListener("click", e => {
  if (!menu.hidden && !menu.contains(e.target) && !avatar.contains(e.target)) { menu.hidden = true; avatar.setAttribute("aria-expanded", "false"); }
});
$("#editProfile").addEventListener("click", () => { menu.hidden = true; onboarding(); });
$("#wipe").addEventListener("click", () => {
  menu.hidden = true;
  openDialog("Удалить мои данные?", h("p", {}, "Профиль кожи, косметичка, дневник и программы будут удалены без возможности восстановления."), [
    btn("Отмена", "pill", closeDialog),
    btn("Удалить", "pill primary", async () => {
      try {
        await api(`/profile/${pid}`, {method: "DELETE"});
        pid = newId(); try { localStorage.setItem("profileId", pid); } catch (e) { /* без сохранения */ }
        closeDialog(); chat.reset(); toast("Данные удалены.");
        await loadProfile(); refreshStatus(); route();
      } catch (e) { fail(e); }
    })]);
});

// ---------------------------------------------------------------- консультант
const chat = (() => {
  const log = $("#log"), form = $("#composer"), input = $("#q"), send = $("#send"), context = $("#context");
  let state = null, busy = false, dialogNo = 0;
  const MARKS = {ok: "✓", irritation: "!", evidence: "✕", none: "i"};
  const list = (tag, items, cls) => h(tag, {class: cls}, items.map(x => h("li", {}, x)));
  const render = {
    text: b => h("div", {class: "text"}, b.text),
    note: b => h("div", {class: "note"}, b.text),
    title: b => h("div", {class: "title"}, h("h2", {}, b.text), b.sub ? h("span", {}, b.sub) : null),
    list: b => h("section", {class: "block"}, b.title ? h("h3", {}, b.title) : null, list("ul", b.items)),
    composition(b) {
      const fold = h("div", {hidden: !b.open}, list("ol", b.ingredients));
      const head = btn(`Полный состав · ${b.ingredients.length}`, "linkish", () => { fold.hidden = !fold.hidden; head.setAttribute("aria-expanded", String(!fold.hidden)); },
        {"aria-expanded": String(!!b.open)});
      return h("section", {class: "block"}, head, fold);
    },
    verdict: b => h("div", {class: "verdict v-" + b.level}, h("span", {class: "mark", "aria-hidden": "true"}, MARKS[b.level] || "i"),
      b.title ? h("strong", {}, b.title) : null, h("p", {}, b.text)),
    table(b) {
      return h("div", {class: "table block"}, h("table", {},
        h("thead", {}, h("tr", {}, h("th"), b.columns.map(c => h("th", {scope: "col"}, c)))),
        h("tbody", {}, b.rows.map(([name, cells]) => h("tr", {}, h("th", {scope: "row"}, name), cells.map(c => h("td", {}, c)))))));
    },
    routine: b => h("div", {class: "routine-block"}, b.slots.map(slot => h("section", {class: "block"}, h("h3", {}, slot.title),
      h("ol", {}, slot.steps.map(s => h("li", {}, h("small", {}, s.step), h("span", {}, s.name), s.why ? h("em", {}, s.why) : null,
        s.swap ? btn("Заменить", "pill small", () => ask(s.swap, "Заменить: " + s.step.toLowerCase()), {"data-ask": "1"}) : null)))))),
    choices: b => h("div", {class: "choices"}, b.title ? h("h3", {}, b.title) : null,
      b.options.map(o => btn(o.label, "pill small", () => ask(o.send, o.label), {"data-ask": "1"}))),
  };

  function productCard(p, n) {
    const inci = h("div", {class: "inci", hidden: true});
    const toggle = btn("Показать состав ▾", "linkish", async () => {
      if (!inci.hidden) { inci.hidden = true; toggle.textContent = "Показать состав ▾"; return; }
      if (!inci.childElementCount) {
        try { const d = await api(`/products/${p.id}`); inci.append(d.inci.length ? d.inci.join(", ") : "Состав в базе не указан."); } catch (e) { return fail(e); }
      }
      inci.hidden = false; toggle.textContent = "Скрыть состав ▴";
    });
    const add = btn("В косметичку", "pill primary small", () => addToBag([p.id]).then(r => { if (r) { add.textContent = "В косметичке ✓"; add.disabled = true; } }));
    const head = h("header", {});
    head.insertAdjacentHTML("afterbegin", jarSvg(SHAPE_OF[p.category] || "bottle"));
    head.append(h("div", {}, h("div", {class: "brand"}, p.brand), h("h4", {}, p.name)));
    return h("article", {class: "product in", style: `--d:${n * 80}ms`},
      head, p.why.length ? list("ul", p.why, "why") : null,
      p.key.length ? h("div", {class: "chips"}, p.key.map(k => h("span", {class: "tag"}, k))) : null,
      p.consider.length ? list("ul", p.consider, "care") : null, p.usage ? h("div", {class: "use"}, p.usage) : null,
      toggle, inci,
      h("div", {class: "actions"}, add, h("a", {class: "pill small", href: `#/lab/${p.id}`}, "Разбор в Skin Lab"),
        p.price ? h("span", {class: "price"}, p.price) : null));
  }

  const lock = on => { busy = on; send.disabled = on; document.querySelectorAll("[data-ask]").forEach(b => { b.disabled = on; }); };

  async function ask(question, shown = question) {
    question = question.trim();
    if (!question || busy) return;
    if (location.hash && location.hash !== "#/") location.hash = "#/";
    $("#hero").classList.add("compact");
    lock(true);
    const mine = dialogNo;
    const me = h("div", {class: "me in"}, shown);
    const answer = h("div", {class: "answer glass"});
    const bot = h("div", {class: "bot in"}, h("span", {class: "bubble", "aria-hidden": "true"}), answer);
    const wait = h("div", {class: "typing", role: "status"}, h("i"), h("i"), h("i"), " Консультант думает…");
    log.append(me, wait);
    me.scrollIntoView({block: "start", behavior: calm.matches ? "auto" : "smooth"});
    let count = 0;
    const add = node => {
      if (!bot.isConnected) log.insertBefore(bot, wait);
      node.classList.add("in"); node.style.setProperty("--d", Math.min(count++, 6) * 80 + "ms");
      answer.append(node);
    };
    const handle = ev => {
      if (mine !== dialogNo) return;
      if (ev.type === "block" && render[ev.block.kind]) add(render[ev.block.kind](ev.block));
      else if (ev.type === "products") add(h("div", {class: "products"}, ev.items.map(productCard)));
      else if (ev.type === "error") add(h("div", {class: "error"}, ev.message));
      else if (ev.type === "state") {
        state = ev.state;
        context.replaceChildren(...(ev.context && ev.context.length ? [h("span", {}, "Учитываю:"), ...ev.context.map(x => h("span", {class: "tag"}, x))] : []));
      }
    };
    try {
      const res = await fetch("/chat", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({question, profile_id: pid, state, today: today()})});
      if (!res.ok) throw new Error("HTTP " + res.status);
      const reader = res.body.getReader(), decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const {value, done} = await reader.read();
        buffer += decoder.decode(value, {stream: !done});
        let i;
        while ((i = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, i).trim(); buffer = buffer.slice(i + 1);
          if (line) handle(JSON.parse(line));
        }
        if (done) break;
      }
      if (!count) throw new Error("пустой ответ");
    } catch (error) {
      console.error(error);
      if (mine === dialogNo) add(h("div", {class: "error"}, "Не получается получить ответ. Проверьте, что сервер запущен, и повторите вопрос."));
    }
    wait.remove(); lock(false);
  }

  form.addEventListener("submit", e => {
    e.preventDefault();
    if (busy || !input.value.trim()) return;
    const q = input.value; input.value = ""; ask(q); input.focus();
  });
  document.querySelectorAll("#hero [data-q]").forEach(b => b.addEventListener("click", () => ask(b.dataset.q, b.textContent)));
  document.querySelectorAll("#hero [data-go]").forEach(b => b.addEventListener("click", () => { location.hash = b.dataset.go; }));
  return {
    ask, show() { bubbles($("#hero .field-bubbles")); },
    reset() { dialogNo++; state = null; log.replaceChildren(); context.replaceChildren(); $("#hero").classList.remove("compact"); },
  };
})();

async function refreshStatus() {
  const pill = $("#dayStatus");
  try {
    const t = await api("/today", {query: {profile_id: pid, today: today()}});
    if (!t.bag_count) { pill.className = "status-pill"; pill.textContent = "Косметичка пуста — начните с подбора ухода"; return; }
    const slot = new Date().getHours() < 15 ? ["am", "утро"] : ["pm", "вечер"];
    const s = t.slots[slot[0]];
    const skin = t.skin ? (t.alarm ? "Реакция кожи" : t.skin === "Норма" ? "Кожа в норме" : `Кожа: ${t.skin.toLowerCase()}`) : "Отметьте, как кожа сегодня";
    pill.className = "status-pill " + (t.alarm ? "alert" : t.skin ? "ok" : "");
    pill.textContent = s.total ? `${skin} · ${slot[1]} выполнено ${s.done} из ${s.total}` : skin;
  } catch (e) { pill.textContent = "Нет связи с сервером"; }
}

// ---------------------------------------------------------------- подбор
const pick = (() => {
  const box = $("#pickSteps");
  const OPTIONS = [["shine", "Жирный блеск"], ["pores", "Расширенные поры"], ["acne", "Постакне"], ["dehydration", "Обезвоживание"],
    ["pigmentation", "Пигментация"], ["redness", "Покраснение"], ["aging", "Морщины"], ["barrier", "Барьер"]];
  const chosen = new Set();
  let steps = 5, picked = {}, data = null, touched = false, timer = 0;
  const chips = $("#concerns");
  function drawChips() {
    chips.replaceChildren(...OPTIONS.map(([v, l]) => btn(l, "chip", () => {
      touched = true; chosen.has(v) ? chosen.delete(v) : chosen.add(v); drawChips(); later();
    }, {"aria-pressed": String(chosen.has(v))})));
    $("#stepCount").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(Number(b.dataset.n) === steps)));
  }
  $("#stepCount").addEventListener("click", e => { const n = e.target.closest("button"); if (!n) return; steps = Number(n.dataset.n); drawChips(); later(); });
  const later = () => { clearTimeout(timer); timer = setTimeout(load, 250); };

  async function load() {
    box.classList.add("loading");
    try {
      data = await api("/pick", {method: "POST", key: "view:pick", body: {profile_id: pid, concerns: [...chosen].filter(c => c !== "shine"), shine: chosen.has("shine"), steps}});
      for (const s of data.steps) {
        const ids = s.options.map(o => o.id);
        if (!(s.category in picked) || (picked[s.category] && !ids.includes(picked[s.category]))) picked[s.category] = ids[0] || null;
      }
      draw();
    } catch (e) { fail(e); }
    box.classList.remove("loading");
  }
  function draw() {
    $("#pickProfile").textContent = data.profile ? `Профиль: ${data.profile}` : "Профиль не заполнен — подбор общий.";
    box.replaceChildren(...data.steps.map((s, i) => {
      const sel = s.options.find(o => o.id === picked[s.category]);
      return h("section", {class: "step in", style: `--d:${i * 70}ms`},
        h("h2", {class: "step-title"}, h("b", {}, String(i + 1).padStart(2, "0")), h("strong", {}, s.title),
          h("span", {class: "muted small"}, sel ? sel.schedule : "")),
        s.options.length ? h("div", {class: "options"}, s.options.map(o => btn([
          h("span", {class: "brand"}, o.brand), h("strong", {}, o.name), h("span", {class: "why"}, o.why),
          o.in_bag ? h("span", {class: "owned"}, " · уже в косметичке") : null, h("span", {class: "tick bubble", "aria-hidden": "true"}, "✓")],
          "option", () => { picked[s.category] = picked[s.category] === o.id ? null : o.id; draw(); }, {"aria-pressed": String(picked[s.category] === o.id)})))
          : h("p", {class: "empty card"}, "Под эти условия в базе ничего не нашлось. Попробуйте снять часть отметок."));
    }));
    const ids = Object.values(picked).filter(Boolean).filter(id => !data.steps.some(s => s.options.some(o => o.id === id && o.in_bag)));
    $("#saveBar").hidden = !ids.length;
    $("#saveText").replaceChildren(h("b", {}, `Выбрано: ${ids.length}`), " · попадут в косметичку, а дневник расставит их по порядку нанесения");
    $("#saveBag").onclick = async () => { if (await addToBag(ids)) location.hash = "#/ritual"; };
  }
  async function programs() {
    const wrap = $("#programs");
    try {
      const list = await api("/programs", {key: "view:programs", query: {profile_id: pid, today: today()}});
      wrap.replaceChildren(...list.map(p => btn([h("strong", {}, p.name), h("span", {}, p.summary), p.status ? h("span", {class: "state"}, p.status) : null],
        "program" + (p.state === "active" ? " active" : ""), () => program(p))));
    } catch (e) { wrap.replaceChildren(h("p", {class: "muted small"}, e.message)); }
  }
  function program(p) {
    if (p.state === "active") {
      return openDialog(p.name, h("p", {}, `${p.summary}. Сейчас ${p.status}.`), [btn("Оставить", "pill", closeDialog),
        btn("Завершить программу", "pill primary", async () => {
          try { await api("/programs/stop", {method: "POST", body: {profile_id: pid, today: today()}}); closeDialog(); toast("Программа завершена, дневник перестроен."); programs(); } catch (e) { fail(e); }
        })]);
    }
    if (p.state === "needs") {
      const q = /ретино/.test(p.status) ? "подбери сыворотку с ретинолом" : "подбери тоник с кислотами";
      return openDialog(p.name, h("p", {}, `Для этой программы ${p.status}. Подобрать подходящее средство?`), [btn("Позже", "pill", closeDialog),
        btn("Подобрать", "pill primary", () => { closeDialog(); chat.ask(q); })]);
    }
    openDialog(p.name, [h("p", {}, p.summary + "."), h("p", {class: "muted small"}, "Начнётся сегодня: частота активов и дни в дневнике будут меняться по неделям. Текущая программа, если есть, завершится.")],
      [btn("Отмена", "pill", closeDialog), btn("Начать", "pill primary", async () => {
        try { await api(`/programs/${p.id}/start`, {method: "POST", body: {profile_id: pid, today: today()}}); closeDialog();
          toast("Программа началась: дни расставлены в дневнике."); programs(); } catch (e) { fail(e); }
      })]);
  }
  return {
    show() {
      bubbles($("#view-pick .field-bubbles"), 5);
      if (!touched) {
        chosen.clear();
        (profile && profile.concerns || []).forEach(c => chosen.add(c));
        if (profile && profile.skin_type === "oily") chosen.add("shine");
      }
      drawChips(); load(); programs();
    },
  };
})();

// Добавление и замена средства: сначала предварительный вариант календаря с причинами, потом подтверждение.
function addToBag(productIds, replaceItemId = null) {
  return new Promise(async resolve => {
    let pre;
    try { pre = await api("/bag/preview", {method: "POST", body: {profile_id: pid, product_ids: productIds, replace_item_id: replaceItemId, today: today()}}); }
    catch (e) { fail(e); return resolve(null); }
    const list = pre.changes.length ? changeList(pre.changes)
      : h("p", {class: "muted small"}, "Календарь на ближайшие две недели не изменится.");
    let done = false;
    dialog.addEventListener("close", () => { if (!done) resolve(null); }, {once: true});
    openDialog(replaceItemId ? "Заменить средство?" : "Добавить в косметичку?", [
      h("p", {class: "muted small"}, `Что изменится в календаре на ${pre.days} дней:`), list,
      ...(pre.warnings || []).map(w => h("p", {class: "note-box warn"}, w))],
      [btn("Отмена", "pill", closeDialog), btn("Подтвердить", "pill primary", async () => {
        try {
          const r = await api("/bag", {method: "POST", body: {profile_id: pid, product_ids: productIds, replace_item_id: replaceItemId, today: today()}});
          done = true; closeDialog();
          (r.warnings || []).forEach(w => toast(w, "warn"));
          toast(r.added.length ? "Готово: календарь обновлён." : "Это средство уже в косметичке.");
          refreshStatus(); resolve(r);
        } catch (e) { fail(e); }
      })]);
  });
}

// ---------------------------------------------------------------- Skin Lab
const lab = (() => {
  const result = $("#analysisResult");
  const MODES = [["composition", "По составу"], ["action", "По действию"], ["personal", "Для моей кожи"]];
  let mode = "inci", timer = 0, lastId = null, source = null, options = null;
  function setMode(m) {
    mode = m;
    $("#modes").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.mode === m)));
    $("#modeInci").hidden = m !== "inci"; $("#modeName").hidden = m !== "name";
    if (m === "routine") { history.replaceState(null, "", "#/lab/routine"); routineReview(); }
  }
  async function loadOptions() {
    if (options) return;
    try {
      options = await api("/lab/options");
      $("#inciCategory").append(...options.categories.map(c => h("option", {value: c.value}, c.label)));
      $("#inciPurpose").append(...options.purposes.map(c => h("option", {value: c.value}, c.label)));
    } catch (e) { fail(e); }
  }
  $("#modes").addEventListener("click", e => { const b = e.target.closest("button"); if (b) setMode(b.dataset.mode); });
  $("#analyze").addEventListener("click", () => {
    const text = $("#inci").value.trim();
    if (!text) return toast("Вставьте состав: ингредиенты через запятую.", "warn");
    history.replaceState(null, "", "#/lab");
    lastId = null;
    run({inci: text, category: $("#inciCategory").value || null, purpose: $("#inciPurpose").value ? [$("#inciPurpose").value] : []});
  });
  $("#findName").addEventListener("input", e => { clearTimeout(timer); timer = setTimeout(() => search(e.target.value, $("#nameResults"), p => { location.hash = `#/lab/${p.id}`; }, "view:lab-search"), 250); });

  // Последний запрос побеждает: предыдущий разбор отменяется и его ответ не перерисует экран.
  async function run(body) {
    source = body;
    $("#scan").classList.add("busy"); result.classList.add("loading");
    try { draw(await api("/analysis", {method: "POST", key: "view:analysis", body: {profile_id: pid, ...body}})); }
    catch (e) { fail(e); if (e.name === "AbortError") return; }
    $("#scan").classList.remove("busy"); result.classList.remove("loading");
  }
  const body = extra => ({profile_id: pid, ...source, ...extra});

  function tiles(map) {
    const detail = h("div", {class: "tile-detail", "aria-live": "polite"});
    const grid = h("div", {class: "tiles", role: "group", "aria-label": "Группы компонентов"});
    const open = t => {
      grid.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.key === t.key)));
      detail.replaceChildren(h("h3", {}, t.title), h("p", {class: "muted small"}, t.about),
        t.components.length ? h("ul", {class: "comps"}, t.components.map(c => h("li", {class: "comp"},
          h("div", {class: "comp-row"}, h("b", {}, c.name), h("span", {class: "muted small"}, `№ ${c.position}${c.percent ? " · " + c.percent : ""}${c.trace ? " · в следовых количествах" : ""}`)),
          h("p", {}, c.role))))
          : h("p", {class: "muted small"}, "Компонентов этой группы в составе не найдено."));
    };
    map.forEach(t => grid.append(btn([h("strong", {}, t.title), h("span", {}, t.count ? `${t.count} ${t.count === 1 ? "компонент" : t.count < 5 ? "компонента" : "компонентов"}` : "нет")],
      "tile t-" + t.key + (t.count ? "" : " empty"), () => open(t), {"data-key": t.key, "aria-pressed": "false"})));
    const first = map.find(t => t.count && t.key !== "base") || map[0];
    open(first);
    return h("section", {class: "glass panel in", style: "--d:80ms"}, h("div", {class: "shelf-head"}, h("h2", {}, "Карта состава"),
      h("span", {class: "muted small"}, "Число — сколько компонентов, а не их доля в формуле")), grid, detail);
  }

  function analogCard(a, r) {
    const why = h("div", {class: "why-box", hidden: true},
      a.level ? h("p", {}, h("b", {}, `Сходство: ${a.level}`), ` — общих ингредиентов ${a.common} из ${a.total}`) : null,
      a.shared?.length ? h("p", {}, "Общие ключевые: " + a.shared.join(", ")) : null,
      a.functions?.length ? h("p", {}, "Те же функции: " + a.functions.join(", ")) : null,
      a.action_covered?.length ? h("p", {}, "Закрывает задачи: " + a.action_covered.join(", ")) : null,
      a.missing?.length ? h("p", {}, "Нет из оригинала: " + a.missing.join(", ")) : null,
      a.action_missing?.length ? h("p", {}, "Не закрывает: " + a.action_missing.join(", ")) : null,
      a.lost_functions?.length ? h("p", {}, "Теряется действие: " + a.lost_functions.join(", ")) : null,
      a.extra?.length ? h("p", {}, "Дополнительно: " + a.extra.join(", ")) : null,
      ...(a.differences || []).map(d => h("p", {}, d[0].toUpperCase() + d.slice(1) + ".")));
    const whyBtn = btn("Почему аналог?", "pill small", () => { why.hidden = !why.hidden; whyBtn.setAttribute("aria-expanded", String(!why.hidden)); }, {"aria-expanded": "false"});
    const fit = a.fit || {};
    return h("li", {class: "analog " + (fit.level || "")},
      h("div", {}, h("div", {class: "brand"}, a.brand), h("strong", {}, a.name),
        h("span", {class: "muted small"}, ` · ${a.kind}${a.same_formula ? " · та же формула" : ""}`)),
      h("p", {class: "fit small"}, fit.text || ""),
      h("div", {class: "chips"}, whyBtn, btn("Сравнить составы", "pill small", () => compare(a)),
        h("a", {class: "pill small", href: `#/lab/${a.id}`}, "Разбор")), why);
  }
  async function compare(a) {
    try {
      const c = await api("/analogs/compare", {method: "POST", body: body({other_id: a.id})});
      const col = (title, list) => h("div", {}, h("h3", {}, title), list.length ? h("ul", {class: "small"}, list.map(x => h("li", {}, x.name, x.role ? h("span", {class: "muted"}, ` — ${x.role}`) : null)))
        : h("p", {class: "muted small"}, "—"));
      openDialog(`Сравнение с ${a.full}`, [h("div", {class: "compare"}, col("Общие", c.shared), col("Только в исходном", c.only_a), col(`Только в ${a.name}`, c.only_b)),
        h("p", {class: "muted small"}, c.note)], btn("Закрыть", "pill primary", closeDialog));
    } catch (e) { fail(e); }
  }
  function analogs(r) {
    const box = h("section", {class: "glass panel in", style: "--d:140ms"});
    const list = h("ul", {class: "analogs"});
    const foot = h("div", {class: "analog-foot"});
    let current = r.analogs, offset = 0, purpose = (source.purpose || [])[0] || "";
    const modes = h("div", {class: "seg"}, MODES.map(([m, l]) => btn(l, "", () => load(m, 0), {"data-m": m})));
    const purposeSel = h("select", {class: "input small", "aria-label": "Задача для поиска по действию", onchange: e => { purpose = e.target.value; load("action", 0); }},
      h("option", {value: ""}, "Задачи исходного средства"), (options?.purposes || []).map(p => h("option", {value: p.value, selected: p.value === purpose}, p.label)));
    async function load(m, off) {
      list.classList.add("loading");
      try { current = await api("/analogs", {method: "POST", key: "view:analogs", body: body({mode: m, offset: off, purpose: purpose ? [purpose] : []})}); offset = off; paint(off > 0); }
      catch (e) { fail(e); }
      list.classList.remove("loading");
    }
    function paint(append) {
      modes.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.m === current.mode)));
      purposeSel.hidden = current.mode !== "action";
      if (!append) list.replaceChildren();
      list.append(...current.items.map(a => analogCard(a, r)));
      const parts = current.notice && !append ? [h("p", {class: "note-box info"}, current.notice)] : [];
      if (!current.items.length && !append) {
        parts.push(h("p", {class: "muted small"}, current.reason || "Подходящих средств не нашлось."));
        if (current.alternatives?.length) parts.push(h("p", {class: "label"}, "Функциональные альтернативы"),
          h("ul", {class: "analogs"}, current.alternatives.map(a => analogCard(a, r))));
      }
      if (current.more) parts.push(btn("Показать ещё", "pill small", () => load(current.mode, offset + current.items.length)));
      foot.replaceChildren(...parts);
    }
    box.append(h("div", {class: "shelf-head"}, h("h2", {}, "Аналоги"), modes), purposeSel,
      h("p", {class: "muted small"}, "По составу — похожая формула без учёта профиля; по действию — те же задачи другими компонентами; для моей кожи — с учётом ограничений профиля."),
      list, foot);
    if (current.need_category) {
      const sel = h("select", {class: "input small", "aria-label": "Тип средства"}, h("option", {value: ""}, "Выберите тип"),
        (options?.categories || []).map(c => h("option", {value: c.value}, c.label)));
      sel.addEventListener("change", () => { if (sel.value) { $("#inciCategory").value = sel.value; run({...source, category: sel.value}); } });
      foot.replaceChildren(h("p", {class: "muted small"}, current.reason), sel);
      modes.hidden = true;
    } else paint(false);
    return box;
  }
  function aiBlock() {
    const box = h("section", {class: "glass panel in ai-box", style: "--d:180ms"}, h("h2", {}, "Объяснение AI"),
      h("p", {class: "muted small"}, "Модель пересказывает только проверенные факты разбора. Утверждения, которых нет в данных, отбрасываются."));
    const go = btn("Объяснить", "pill primary small", async () => {
      go.disabled = true; go.textContent = "Объясняю…";
      try {
        const x = await api("/analysis/explain", {method: "POST", key: "view:explain", body: body({})});
        const parts = x.available ? [x.summary && h("p", {}, x.summary),
          x.pros?.length && h("div", {}, h("p", {class: "label"}, "Плюсы"), h("ul", {class: "small"}, x.pros.map(t => h("li", {}, t)))),
          x.cons?.length && h("div", {}, h("p", {class: "label"}, "Минусы"), h("ul", {class: "small"}, x.cons.map(t => h("li", {}, t)))),
          x.for_you && h("p", {}, h("b", {}, "Для вас: "), x.for_you), x.analogs && h("p", {}, h("b", {}, "Аналоги: "), x.analogs)].filter(Boolean)
          : [h("p", {class: "muted small"}, x.reason)];
        go.replaceWith(...parts);
      } catch (e) { fail(e); go.disabled = false; go.textContent = "Объяснить"; }
    });
    box.append(go);
    return box;
  }
  function draw(r) {
    const v = r.verdict;
    const verdict = h("section", {class: "glass verdict-card in"},
      h("div", {class: "ring " + v.level}, h("span", {class: "bubble " + (v.level === "conflict" ? "rose" : "")}, h("b", {}, {conflict: "Есть конфликт", caution: "С оговорками", no_known: "Без известных рисков", unknown: "Общий разбор"}[v.level] || v.title))),
      h("div", {}, h("p", {class: "muted small"}, `${r.title} · ${r.kind}${r.category_guessed ? " (тип определён по составу)" : ""}`),
        h("h2", {}, v.title), v.summary?.length ? h("ul", {class: "small"}, v.summary.map(x => h("li", {}, x))) : null,
        v.reasons.length ? h("ul", {class: "small reasons"}, v.reasons.map(x => h("li", {}, x))) : null,
        h("div", {class: "facts"}, r.facts.map(f => h("span", {class: f.found ? "bad" : ""}, `${f.label}: ${f.value}`))),
        h("details", {class: "limits"}, h("summary", {}, "Ограничения разбора"), h("ul", {class: "small"}, r.limits.map(x => h("li", {}, x))))));
    const side = h("aside", {class: "side"});
    side.append(h("section", {class: "glass panel in", style: "--d:120ms"}, h("h3", {}, "С вашей рутиной"),
      r.bag_count ? (r.bag.length ? h("div", {class: "notes"}, r.bag.map(n => h("div", {class: "note-box " + n.level}, h("span", {}, n.text))))
        : h("p", {class: "muted small"}, "Конфликтов и повторов с вашими средствами не видно."))
        : h("p", {class: "muted small"}, "Косметичка пуста — сравнивать не с чем.")));
    if (r.product) {
      side.append(r.in_bag ? h("a", {class: "pill", href: "#/ritual"}, "Уже в Skin Ritual")
        : btn("Добавить в Skin Ritual", "pill glow", async () => { if (await addToBag([r.product.id])) run({product_id: r.product.id}); }),
        h("a", {class: "pill small", href: `#/future?product=${r.product.id}`}, "Что ожидать: Skin Future"));
    } else side.append(h("p", {class: "muted small"}, "Чтобы добавить средство, найдите его по названию."));
    result.replaceChildren(h("div", {class: "analysis-grid"}, h("div", {style: "display:grid;gap:22px;min-width:0;grid-template-columns:minmax(0,1fr)"}, verdict, tiles(r.map), analogs(r), aiBlock()), side));
  }
  async function routineReview() {
    result.classList.add("loading");
    try {
      const r = await api("/lab/routine", {key: "view:analysis", query: {profile_id: pid}});
      result.replaceChildren(h("section", {class: "glass panel in"}, h("h2", {}, "Проверка всей рутины"), h("p", {}, r.summary),
        r.findings.length ? h("div", {class: "notes"}, r.findings.map(f => h("div", {class: "note-box " + f.level}, h("span", {}, f.text)))) : null,
        r.count ? h("a", {class: "pill small", href: "#/ritual"}, "Открыть Skin Ritual") : h("a", {class: "pill primary small", href: "#/pick"}, "Подобрать уход")));
    } catch (e) { fail(e); }
    result.classList.remove("loading");
  }
  return {
    async show(arg) {
      await loadOptions();
      if (arg === "routine") { setMode("routine"); return; }
      if (arg && Number(arg) !== lastId) {
        lastId = Number(arg); setMode("name");
        api(`/products/${arg}`, {key: "view:lab-name"}).then(p => { $("#findName").value = p.full; $("#nameResults").replaceChildren(); }).catch(() => {});
        run({product_id: lastId});
      } else if (!arg && !lastId && !result.childElementCount) setMode(mode === "routine" ? "inci" : mode);
    },
  };
})();

async function search(q, list, onPick, key = "view:search") {
  list.hidden = false;
  if (q.trim().length < 2) { inflight.get(key)?.abort(); list.replaceChildren(); list.hidden = true; return; }
  try {
    const found = await api("/products/search", {key, query: {q}});
    list.replaceChildren(...(found.length ? found.map(p => h("li", {}, btn([p.full, h("small", {}, p.kind)], "", () => onPick(p))))
      : [h("li", {class: "muted small", style: "padding:8px 12px"}, "В базе не нашлось. Проверьте название.")]));
  } catch (e) { fail(e); }
}

// ---------------------------------------------------------------- косметичка
const bag = (() => {
  const COLORS = [["blue", "голубой"], ["lilac", "лиловый"], ["peach", "персиковый"], ["mint", "мятный"], ["lemon", "лимонный"], ["pink", "розовый"], ["aqua", "аква"]];
  const FREQ = [[1, 7, "Каждый день"], [2, 4, "Через день"], [2, 3, "3 раза в неделю"], [3, 2, "2 раза в неделю"], [7, 1, "1 раз в неделю"]];
  const PAO = [3, 6, 9, 12, 18, 24, 36];
  let data = null, selected = null, fresh = null, noteTimer = 0;

  $("#bagFind").addEventListener("input", e => { clearTimeout(noteTimer); noteTimer = setTimeout(() => search(e.target.value, $("#bagResults"), add), 250); });
  async function add(p, replace = null) {
    $("#bagResults").hidden = true; $("#bagFind").value = "";
    const r = await addToBag([p.id], replace);
    if (!r) return;
    if (r.added.length) fresh = r.added[0];
    data = r; selected = r.added[0] || r.items.find(i => i.product_id === p.id)?.id;
    history.replaceState(null, "", `#/ritual/${selected}`); draw(); diary.reload();
  }
  function replaceDialog(i) {
    const list = h("ul", {class: "search-results"});
    const input = h("input", {class: "input", autocomplete: "off", placeholder: "Чем заменить: название средства"});
    input.addEventListener("input", () => { clearTimeout(noteTimer); noteTimer = setTimeout(() => search(input.value, list, p => { closeDialog(); add(p, i.id); }, "view:replace"), 250); });
    openDialog(`Заменить ${i.short}`, [h("p", {class: "muted small"}, "Перед заменой покажу, что изменится в календаре."), input, list], btn("Отмена", "pill", closeDialog));
  }

  // Изменения уходят по очереди: ответ на прошлое изменение не перезапишет следующее.
  function patch(body, note = "Сохранено") {
    const id = selected;
    return serial("bag", async () => {
      try {
        const r = await api(`/bag/${id}`, {method: "PATCH", body: {profile_id: pid, today: today(), ...body}});
        data = r; if (selected === id) draw();
        const s = $("#savedNote"); if (s) s.textContent = note + (("slot" in body || "max_per_week" in body || "paused_until" in body || body.resume) ? " · календарь обновлён" : "");
        if ("slot" in body || "max_per_week" in body || "paused_until" in body || body.resume) diary.reload();
      } catch (e) { fail(e); load(); }
    });
  }

  function shelf(title, hintText, items) {
    return h("section", {}, h("div", {class: "shelf-head"}, h("h2", {}, title), h("span", {class: "muted small"}, hintText)),
      h("div", {class: "shelf"}, items.length ? items.map(i => {
        const node = jar({shape: i.shape, color: i.color, name: i.short, label: i.full, meta: i.schedule, size: "l",
          active: i.group !== "base", pressed: i.id === selected, onclick: () => { selected = i.id; history.replaceState(null, "", `#/ritual/${i.id}`); draw(); }});
        node.classList.add(i.id === fresh ? "pop" : "sway");
        node.style.position = "relative";
        if (i.badges.length) node.prepend(h("span", {class: "badge " + i.badges[0].level}, i.badges[0].text));
        return node;
      }) : h("p", {class: "shelf-empty small"}, title === "Каждый день" ? "Здесь будет базовый уход." : "Активы появятся здесь: дни для них дневник выберет сам.")));
  }

  function editor(i) {
    const freq = FREQ.find(([g, m]) => g === i.min_gap_days && m === i.max_per_week);
    const select = h("select", {class: "input", id: "freq", onchange: e => { const [g, m] = e.target.value.split(":").map(Number); patch({min_gap_days: g, max_per_week: m}); }},
      freq ? null : h("option", {value: `${i.min_gap_days}:${i.max_per_week}`, selected: true}, i.schedule.split(" · ").pop()),
      FREQ.map(([g, m, l]) => h("option", {value: `${g}:${m}`, selected: freq && g === i.min_gap_days && m === i.max_per_week}, l)));
    const left = i.expires_in_days;
    const total = i.pao_months ? i.pao_months * 30.4 : 0;
    const level = left == null ? "" : left < 0 ? "alert" : left <= 30 ? "warn" : "";
    const leftText = left == null ? (i.pao_months ? "укажите дату вскрытия" : "не указан") : left < 0 ? "срок вышел"
      : left > 60 ? `ещё ${Math.round(left / 30.4)} мес` : `ещё ${left} дн.`;
    const note = h("textarea", {class: "input", id: "note", maxlength: 500, placeholder: "Например: щиплет, если наносить на влажную кожу"});
    note.value = i.note || "";
    note.addEventListener("input", () => { clearTimeout(noteTimer); noteTimer = setTimeout(() => patch({note: note.value}), 600); });
    const paused = i.paused_until && i.paused_until >= today();
    return h("section", {class: "glass editor in", "aria-label": "Настройки средства"},
      h("div", {}, h("div", {class: "brand"}, i.brand), h("h2", {}, i.name), h("span", {class: "muted small"}, `${i.kind} · ${i.group_label}`)),
      h("div", {}, h("p", {class: "label"}, "Цвет баночки"), h("div", {class: "swatches"}, COLORS.map(([c, l]) =>
        btn("", "swatch", () => patch({color: c}), {style: `background:var(--jar-${c})`, "aria-label": l, "aria-pressed": String(i.color === c)})))),
      h("div", {}, h("p", {class: "label"}, "Когда наносить"), h("div", {class: "seg full"}, [["am", "Утро"], ["pm", "Вечер"], ["both", "Оба"]].map(([v, l]) =>
        btn(l, "", () => patch({slot: v}), {"aria-pressed": String(i.slot === v), disabled: i.category === "sunscreen" && v !== "am"})))),
      h("div", {class: "two"}, h("label", {class: "field"}, h("span", {}, "Частота"), select,
          h("label", {class: "checkline"}, h("input", {type: "checkbox", checked: i.frequency_source === "manufacturer",
            onchange: e => patch({frequency_source: e.target.checked ? "manufacturer" : "user"})}), " по инструкции производителя")),
        h("label", {class: "field"}, h("span", {}, "Открыто"), h("input", {class: "input", type: "date", value: i.opened_at || "", max: today(),
          onchange: e => patch(e.target.value ? {opened_at: e.target.value} : {clear_opened: true})}))),
      h("div", {class: "two"}, h("label", {class: "field"}, h("span", {}, "Годен после вскрытия"), h("select", {class: "input", onchange: e => patch({pao_months: Number(e.target.value)})},
        h("option", {value: "", disabled: true, selected: !i.pao_months}, "Не указан"), PAO.map(m => h("option", {value: m, selected: i.pao_months === m}, `${m} мес`)))),
        h("label", {class: "field"}, h("span", {}, `Остаток: ${i.remaining_pct}%`), h("input", {type: "range", min: 0, max: 100, step: 10, value: i.remaining_pct,
          onchange: e => patch({remaining_pct: Number(e.target.value)})}))),
      h("div", {}, h("div", {class: "pao-row"}, h("span", {}, "Срок после вскрытия"), h("b", {class: level}, leftText)),
        h("div", {class: "meter " + level}, h("i", {style: `width:${left == null || !total ? 0 : Math.max(0, Math.min(100, left / total * 100))}%`}))),
      h("label", {class: "field"}, h("span", {}, "Заметка"), note),
      h("div", {class: "in-diary", style: `--jar:var(--jar-${i.color})`}, h("span", {class: "dot", "aria-hidden": "true"}),
        h("span", {}, h("b", {}, "В дневнике: "), paused ? `на паузе до ${shortDate(i.paused_until)}` : i.schedule,
          i.apart_from.length ? ` · не в один день с: ${i.apart_from.join(", ")}` : "", i.program ? ` · по программе «${i.program}»` : "")),
      i.frequency_note ? h("p", {class: "note-box info small"}, i.frequency_note) : null,
      h("p", {class: "saved", id: "savedNote", role: "status"}),
      h("div", {class: "chips"}, h("a", {class: "pill small", href: `#/lab/${i.product_id}`}, "Разбор в Skin Lab"),
        h("a", {class: "pill small", href: `#/future?item=${i.id}`}, "Прогноз изменения"),
        btn("Заменить", "pill small", () => replaceDialog(i)),
        paused ? btn("Снять паузу", "pill small", () => patch({resume: true}, "Пауза снята"))
          : btn("Пауза на 7 дней", "pill small", () => patch({paused_until: shift(today(), 6)}, "Средство на паузе")),
        btn("Убрать", "pill small danger", () => openDialog("Убрать из косметички?", h("p", {}, `${i.full} уйдёт из косметички и будущих дней дневника. Прошлые отметки сохранятся.`),
          [btn("Отмена", "pill", closeDialog), btn("Убрать", "pill primary", async () => {
            try { data = await api(`/bag/${i.id}`, {method: "DELETE", query: {profile_id: pid, today: today()}}); closeDialog(); toast("Убрано. Дневник обновлён.");
              selected = null; history.replaceState(null, "", "#/ritual"); draw(); diary.reload(); refreshStatus(); } catch (e) { fail(e); }
          })]))));
  }

  function draw() {
    const items = data.items;
    $("#bagLead").textContent = items.length ? `${items.length} ${items.length === 1 ? "средство" : items.length < 5 ? "средства" : "средств"}. Нажмите на баночку — цвет, время и частота сразу уйдут в дневник.`
      : "Здесь живут ваши средства: дневник расставляет их по дням.";
    if (!items.length) {
      $("#shelves").replaceChildren(h("div", {class: "glass empty"}, h("h2", {}, "Косметичка пуста"),
        h("p", {}, "Соберите уход по шагам или добавьте то, чем уже пользуетесь."),
        h("a", {class: "pill primary", href: "#/pick"}, "Подобрать уход"), btn("Найти по названию", "pill", () => $("#bagFind").focus())));
      $("#editor").replaceChildren();
      return;
    }
    if (!items.some(i => i.id === selected)) selected = items[0].id;
    $("#shelves").replaceChildren(shelf("Каждый день", "базовый уход", items.filter(i => i.daily)),
      shelf("Активы по графику", "дни расставляются по интервалам", items.filter(i => !i.daily)));
    $("#editor").replaceChildren(editor(items.find(i => i.id === selected)));
    fresh = null;
  }
  async function load() {
    try { data = await api("/bag", {key: "view:bag", query: {profile_id: pid, today: today()}}); draw(); } catch (e) { fail(e); }
  }
  return {
    show(arg) {
      selected = arg ? Number(arg) : selected;
      if (data && arg) draw(); else load();
    },
  };
})();

// ---------------------------------------------------------------- дневник
const diary = (() => {
  const SKIN_STATES = [["normal", "Норма"], ["oily", "Блеск"], ["breakout", "Высыпание"], ["dry", "Сухость"], ["redness", "Покраснение"], ["burning", "Жжение"], ["peeling", "Шелушение"]];
  const ALARM = ["redness", "burning", "peeling"];
  let focus = null, days = {}, view = null, dragged = null;

  async function load() {
    const t = today();
    focus = focus || t;
    const weeks = [...new Set([shift(focus, -1), focus, shift(focus, 1)].map(mondayOf))];
    try {
      const got = await Promise.all(weeks.map((w, n) => api("/diary", {key: `view:diary-${n}`, query: {profile_id: pid, week: w, today: t}})));
      days = {};
      got.forEach(g => g.days.forEach(d => { days[d.date] = d; }));
      view = got.find(g => g.week_start === mondayOf(focus)) || got[0];
      draw();
    } catch (e) { fail(e); }
  }
  const absorb = v => { v.days.forEach(d => { days[d.date] = d; }); if (v.week_start === mondayOf(focus)) view = v; else view = {...view, proposal: v.proposal}; draw(); refreshStatus(); };

  function bars(d) {
    return h("span", {class: "bars", "aria-hidden": "true"}, ["am", "pm"].map(k => {
      const s = d.slots[k];
      const cls = !s.total ? "" : s.done === s.total ? "full" : d.relation === "past" ? "miss" : s.done ? "part" : "";
      return h("i", {class: cls});
    }));
  }
  function drawWeek() {
    const start = mondayOf(focus);
    const cells = [];
    for (let n = 0; n < 7; n++) {
      const date = shift(start, n), d = days[date];
      const b = btn([h("small", {}, ["пн", "вт", "ср", "чт", "пт", "сб", "вс"][n]), h("b", {}, parse(date).getDate()),
        d ? bars(d) : h("span", {class: "bars"}), h("span", {class: "lbl" + (d && d.alarm ? " alarm" : "")}, d && d.skin_label ? d.skin_label : "")],
        "dayb", () => { focus = date; days[shift(date, -1)] && days[shift(date, 1)] ? draw() : load(); },
        {"aria-pressed": String(date === focus), "aria-current": date === today() ? "date" : null, "aria-label": longDate(date)});
      b.addEventListener("dragover", e => { if (dragged && date >= today()) { e.preventDefault(); b.classList.add("drop"); } });
      b.addEventListener("dragleave", () => b.classList.remove("drop"));
      b.addEventListener("drop", e => { e.preventDefault(); b.classList.remove("drop"); if (dragged) move(dragged, date); });
      cells.push(b);
    }
    $("#week").replaceChildren(btn("‹", "nav", () => { focus = shift(focus, -7); load(); }, {"aria-label": "Прошлая неделя"}), ...cells,
      btn("›", "nav", () => { focus = shift(focus, 7); load(); }, {"aria-label": "Следующая неделя"}));
  }

  function jarAction(j, d) {
    if (j.state === "paused") {
      return openDialog(j.name, h("p", {}, j.message || "Средство на паузе."), [btn("Закрыть", "pill", closeDialog),
        btn("Снять паузу", "pill primary", async () => {
          try { await api(`/bag/${j.item}`, {method: "PATCH", body: {profile_id: pid, today: today(), resume: true}}); closeDialog(); toast("Пауза снята, дневник обновлён."); load(); } catch (e) { fail(e); }
        })]);
    }
    if (j.state === "conflict") {
      return openDialog(j.name, h("p", {}, j.message), [btn("Закрыть", "pill", closeDialog), j.can_move ? btn("Перенести", "pill", () => moveDialog(j, d)) : null,
        j.can_mark ? btn("Отметить нанесённым", "pill primary", () => { closeDialog(); mark(j, true); }) : null]);
    }
    if (j.can_mark) return mark(j, j.state !== "done");
    if (j.can_move) return moveDialog(j, d);
    openDialog(j.name, h("p", {}, j.id ? "Базовый шаг стоит каждый день: переносить его не нужно." : "Это предварительный план: он закрепится, когда до дня останется меньше двух недель."), btn("Понятно", "pill primary", closeDialog));
  }
  async function mark(j, done) {
    const node = document.querySelector(`[data-step="${j.id}"]`);
    if (node) { node.classList.toggle("done", done); node.querySelector(".check").textContent = done ? "✓" : ""; }   // сразу, без ожидания
    try { absorb(await serial("diary", () => api(`/diary/steps/${j.id}/mark`, {method: "POST", body: {profile_id: pid, done, today: today()}}))); }
    catch (e) { if (node) { node.classList.toggle("done", !done); node.querySelector(".check").textContent = done ? "" : "✓"; } fail(e); }
  }
  function moveDialog(j, d) {
    const options = [];
    for (let n = 0; n < 7; n++) { const date = shift(today(), n); if (date !== d.date && (!view.plan_until || date <= view.plan_until)) options.push(date); }
    openDialog(`Перенести: ${j.short}`, [h("p", {class: "muted small"}, "Проверю совместимость и интервалы. Остальные дни подстроятся сами."),
      h("div", {class: "chips"}, options.map(date => btn(shortDate(date), "chip", () => { closeDialog(); move(j, date); })))], btn("Отмена", "pill", closeDialog));
  }
  async function move(j, date) {
    dragged = null;
    try { const v = await api(`/diary/steps/${j.id}/move`, {method: "POST", body: {profile_id: pid, to: date, today: today()}}); toast(`${j.short}: перенесено на ${shortDate(date)}.`); focus = date; await load(); absorb(v); }
    catch (e) { fail(e); }
  }

  function skinBlock(d) {
    const selected = new Set(d.skin.states);
    const future = d.relation === "future";
    const save = async (patch = {}) => {
      try { absorb(await api(`/diary/days/${d.date}/skin`, {method: "PUT", body: {profile_id: pid, today: today(), states: [...selected],
        severity: d.skin.severity || 1, note: d.skin.note || "", ...patch}})); } catch (e) { fail(e); load(); }
    };
    const chips = h("div", {class: "chips"}, SKIN_STATES.map(([v, l]) => btn(l, "chip " + (v === "normal" ? "ok" : ALARM.includes(v) ? "alarm" : ""), () => {
      if (selected.has(v)) selected.delete(v); else { if (v === "normal") selected.clear(); else selected.delete("normal"); selected.add(v); }
      save();
    }, {"aria-pressed": String(selected.has(v)), disabled: future})));
    const rows = [h("h3", {}, d.relation === "today" ? "Кожа сегодня" : "Кожа в этот день"), chips];
    if (future) rows.push(h("p", {class: "muted small"}, "Отметить можно в этот день."));
    if (!future && [...selected].some(s => s !== "normal")) {
      rows.push(h("div", {class: "sev"}, "Сила:", h("div", {class: "seg"}, [1, 2, 3].map(n => btn(String(n), "", () => save({severity: n}),
        {"aria-pressed": String((d.skin.severity || 1) === n), "aria-label": `Сила ${n} из 3`})))));
    }
    if (!future && selected.size) {
      const note = h("textarea", {class: "input", maxlength: 500, placeholder: "Заметка: что было необычного", "aria-label": "Заметка о коже"});
      note.value = d.skin.note || "";
      note.addEventListener("change", () => save({note: note.value}));
      rows.push(note);
    }
    return h("div", {class: "skin-row"}, rows);
  }

  function card(date, label) {
    const d = days[date];
    if (!d) return h("article", {class: "glass daycard"}, h("p", {class: "muted"}, "Загрузка…"));
    const slot = (key, title) => {
      const s = d.slots[key];
      const counter = d.relation === "future" ? "в плане" : s.total ? `${s.done} из ${s.total}` : "";
      return [h("div", {class: "slot-head"}, title, h("span", {}, counter)), h("div", {class: "slot"}, s.jars.length ? s.jars.map((j, n) => {
        const node = jar({shape: j.shape, color: j.color, name: j.short, label: `${j.name}, ${title.toLowerCase()}`, num: n + 1, state: j.state,
          size: "", onclick: () => jarAction(j, d), extra: {"data-step": j.id, draggable: j.can_move ? "true" : null, title: j.message || j.name}});
        if (j.can_move) {
          node.addEventListener("dragstart", e => { dragged = j; node.classList.add("dragging"); e.dataTransfer.setData("text/plain", String(j.id)); });
          node.addEventListener("dragend", () => { node.classList.remove("dragging"); setTimeout(() => { dragged = null; }, 50); });
        }
        return node;
      }) : h("span", {class: "none"}, "—"))];
    };
    return h("article", {class: `glass daycard ${d.relation === "today" ? "today" : ""} ${date === focus ? "focus" : ""}`},
      h("header", {}, h("small", {}, label), h("h2", {}, longDate(date))),
      slot("am", "Утро"), slot("pm", "Вечер"), h("div", {class: "ai-hint"}, d.hint), skinBlock(d));
  }
  function relLabel(date) {
    const t = today();
    return date === t ? "Сегодня" : date === shift(t, -1) ? "Вчера" : date === shift(t, 1) ? "Завтра" : WEEKDAY[parse(date).getDay()];
  }
  function draw() {
    drawWeek();
    const p = view && view.proposal;
    $("#proposal").replaceChildren(...(p ? [h("div", {class: "glass banner in"}, h("p", {}, p.summary + " " + p.moves.map(m => m.text).slice(0, 1).join(" ")),
      btn("Посмотреть", "pill primary small", () => preview(p)))] : []));
    if (view && !view.bag_count) {
      $("#days").replaceChildren(h("div", {class: "glass empty", style: "grid-column:1/-1"}, h("h2", {}, "Дневник пока пуст"),
        h("p", {}, "Добавьте средства в косметичку — я расставлю их по дням в порядке нанесения."),
        h("a", {class: "pill primary", href: "#/pick"}, "Подобрать уход"), btn("Добавить по названию", "pill", () => $("#bagFind").focus())));
      return;
    }
    $("#days").replaceChildren(...[-1, 0, 1].map(n => { const date = shift(focus, n); return card(date, relLabel(date)); }));
  }
  function preview(p) {
    openDialog("Перестроить рутину", [h("p", {}, p.summary), h("ul", {class: "moves"}, p.moves.map(m => h("li", {},
      jar({shape: m.shape, color: m.color, name: "", label: m.name, size: "s"}), h("span", {}, m.text))))], [
      btn("Оставить как было", "pill", async () => {
        try { if (p.signature) await api("/diary/rebuild/dismiss", {method: "POST", body: {profile_id: pid, today: today(), signature: p.signature}}); } catch (e) { /* не критично */ }
        closeDialog(); view.proposal = null; draw();
      }),
      btn("Применить", "pill primary", async () => {
        try { absorb(await api("/diary/rebuild/apply", {method: "POST", body: {profile_id: pid, today: today()}})); closeDialog(); toast("Рутина перестроена."); await load(); bag.show(); } catch (e) { fail(e); }
      })]);
  }
  $("#rebuild").addEventListener("click", async () => {
    try {
      const p = await api("/diary/rebuild/preview", {method: "POST", body: {profile_id: pid, today: today()}});
      p.moves.length ? preview(p) : toast(p.summary);
    } catch (e) { fail(e); }
  });
  // на телефоне видна одна карточка: свайп меняет день
  let touchX = null;
  $("#days").addEventListener("touchstart", e => { touchX = e.touches[0].clientX; }, {passive: true});
  $("#days").addEventListener("touchend", e => {
    if (touchX == null) return;
    const dx = e.changedTouches[0].clientX - touchX; touchX = null;
    if (Math.abs(dx) > 60) { focus = shift(focus, dx < 0 ? 1 : -1); days[shift(focus, -1)] && days[shift(focus, 1)] ? draw() : load(); }
  });
  return {
    show(arg, params) { const d = params.get("day"); if (d && /^\d{4}-\d{2}-\d{2}$/.test(d)) focus = d; else if (!focus) focus = today(); load(); },
    reload: () => load(),
  };
})();

// ---------------------------------------------------------------- Skin Journey
const journey = (() => {
  const box = $("#progress");
  const LEGEND = [["normal", "норма"], ["oily", "блеск"], ["breakout", "высыпание"], ["dry", "сухость"], ["redness", "покраснение, жжение, шелушение"]];
  const TREND = {"чаще": "warn", "реже": "ok", "без заметной разницы": "", "мало данных": "muted"};
  async function apply(kind, productId) {
    try {
      draw(await api("/progress/apply", {method: "POST", body: {profile_id: pid, today: today(), kind, product_id: productId}}), await points());
      toast("Готово: изменения уже в календаре."); refreshStatus();
    } catch (e) { fail(e); }
  }
  const points = () => api("/journey/checkpoints", {key: "view:checkpoints", query: {profile_id: pid, today: today()}}).catch(e => { fail(e); return []; });
  function draw(p, checkpoints) {
    const b = p.banner;
    const parts = [h("section", {class: `glass status-banner ${b.status} in`},
      h("span", {class: "bubble " + (b.status === "reaction" ? "rose" : b.status === "normal" ? "green" : ""), "aria-hidden": "true"}, b.status === "reaction" ? "!" : b.status === "normal" ? "✓" : "…"),
      h("div", {}, h("h2", {}, b.title), h("p", {}, b.text)))];
    if (p.alternatives.length) {
      parts.push(h("div", {class: "alts"}, p.alternatives.map((a, n) => h("section", {class: "glass alt in", style: `--d:${n * 80}ms`},
        h("h3", {}, a.title), h("p", {class: "small"}, a.text),
        a.kind === "replace" ? h("ul", {}, (a.products || []).map(x => h("li", {}, h("a", {href: `#/lab/${x.id}`}, `${x.brand} ${x.name}`), " ",
          btn("Заменить на это", "pill small", () => apply("replace", x.id)))))
          : btn("Применить", "pill primary small", () => apply(a.kind))))));
    }
    if (p.doctor) parts.push(h("p", {class: "doctor"}, "Симптомы сильные или держатся несколько дней — покажитесь дерматологу. Уход здесь не заменяет осмотр."));
    const c = p.coverage;
    const heat = h("div", {class: "heat"}, h("span"), ["пн", "вт", "ср", "чт", "пт", "сб", "вс"].map(d => h("span", {class: "h"}, d)),
      p.weeks.map(w => [h("span", {class: "w"}, w.label), w.days.map(d => h("span", {class: `cell ${d.future ? "future" : d.state ? "s-" + d.state : d.missing ? "missing" : ""}`,
        title: `${shortDate(d.date)}: ${d.label || (d.future ? "впереди" : "нет отметки")}${d.severity && d.state !== "normal" ? `, сила ${d.severity}` : ""}`, role: "img",
        "aria-label": `${shortDate(d.date)}: ${d.label || (d.future ? "впереди" : "нет отметки")}`}))]));
    const trends = p.trends.length ? h("table", {class: "table small"}, h("tr", {}, h("th", {}, "Состояние"), h("th", {}, "Недели 1–2"), h("th", {}, "Недели 3–4"), h("th", {}, "Итог")),
      p.trends.map(t => h("tr", {}, h("td", {}, t.label), h("td", {}, `${t.first.days} из ${t.first.observed} отмеч. дн.`), h("td", {}, `${t.second.days} из ${t.second.observed} отмеч. дн.`),
        h("td", {class: TREND[t.trend] || ""}, t.trend))))
      : h("p", {class: "muted small"}, "Симптомов в отметках нет — сравнивать нечего.");
    const ai = h("div", {});
    const explain = btn("Объяснить динамику", "pill small", async () => {
      explain.disabled = true;
      try {
        const x = await api("/journey/explain", {method: "POST", key: "view:journey-explain", body: {profile_id: pid, today: today()}});
        ai.replaceChildren(...(x.available ? [x.summary && h("p", {}, x.summary), x.hypotheses?.length && h("div", {}, h("p", {class: "label"}, "Гипотезы, которые стоит проверить"),
          h("ul", {class: "small"}, x.hypotheses.map(t => h("li", {}, t))))].filter(Boolean) : [h("p", {class: "muted small"}, x.reason)]));
        explain.remove();
      } catch (e) { fail(e); explain.disabled = false; }
    });
    parts.push(h("div", {class: "prog-grid"},
      h("section", {class: "glass panel in"}, h("div", {class: "shelf-head"}, h("h2", {}, "Состояние кожи по дням"),
        h("div", {class: "legend"}, LEGEND.map(([k, l]) => h("span", {}, h("i", {class: "s s-" + k}), l)), h("span", {}, h("i", {class: "s missing"}), "нет отметки"))), heat,
        h("p", {class: "muted small"}, `Отмечено ${c.observed} из ${c.elapsed} дней. Пропущенные дни не считаются днями без симптомов.`),
        h("h3", {}, "Частота симптомов"), trends,
        p.comparable ? null : h("p", {class: "muted small"}, "Для сравнения периодов нужно хотя бы 4 отмеченных дня в каждом.")),
      h("section", {class: "glass panel in", style: "--d:80ms"}, h("h2", {}, "Что видно по отметкам"), h("ul", {class: "insights"}, p.insights.map(x => h("li", {}, x))),
        p.events.length ? [h("h3", {}, "Изменения ухода"), h("ul", {class: "small"}, p.events.map(e => h("li", {}, `${shortDate(e.date)}: ${e.text}`)))] : null,
        h("h3", {}, "Объяснение AI"), h("p", {class: "muted small"}, "Только по посчитанным данным; причинно-следственных выводов модель не делает."), ai, explain,
        h("a", {class: "pill small", href: "#/ritual", style: "margin-top:14px"}, "Отметить кожу в Skin Ritual"))));
    parts.push(h("section", {class: "glass panel in"}, h("h2", {}, "Контрольные точки"),
      checkpoints.length ? h("ul", {class: "checkpoints"}, checkpoints.map(x => h("li", {class: x.due ? "due" : ""},
        h("div", {}, h("b", {}, shortDate(x.date)), " — ", x.title, h("span", {class: "muted small"}, x.due ? " · пора оценить" : ` · через ${x.days_left} дн.`)),
        x.assess_text ? h("p", {class: "muted small"}, x.assess_text) : null,
        btn("Удалить", "pill small", async () => {
          try { await api(`/journey/checkpoints/${x.id}`, {method: "DELETE", query: {profile_id: pid}}); show(); } catch (e) { fail(e); }
        }))))
        : h("p", {class: "muted small"}, "Пока нет. Добавить точку оценки можно в Skin Future после прогноза изменения.")));
    box.replaceChildren(...parts);
  }
  async function show() {
    try {
      const [p, c] = await Promise.all([api("/progress", {key: "view:progress", query: {profile_id: pid, today: today()}}), points()]);
      draw(p, c);
    } catch (e) { fail(e); }
  }
  return {show};
})();

// ---------------------------------------------------------------- Skin Future
const future = (() => {
  const form = $("#futureForm"), result = $("#futureResult");
  let kind = "add", bagData = null, chosen = null, refLoaded = false;
  const FREQ = [[1, 7, "Каждый день"], [2, 4, "Через день"], [2, 3, "3 раза в неделю"], [3, 2, "2 раза в неделю"], [7, 1, "1 раз в неделю"]];
  $("#futureKinds").addEventListener("click", e => { const b = e.target.closest("button"); if (b) { kind = b.dataset.kind; chosen = null; drawForm(); result.replaceChildren(); } });
  const sources = list => h("ul", {class: "sources small"}, list.map(x => h("li", {}, h("a", {href: x.url, target: "_blank", rel: "noopener"}, x.title))));
  function drawForm() {
    $("#futureKinds").querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.kind === kind)));
    if (kind === "add") {
      const list = h("ul", {class: "search-results"}), t = {v: 0};
      const input = h("input", {class: "input", autocomplete: "off", placeholder: "Какое средство хотите добавить?", "aria-label": "Средство"});
      input.addEventListener("input", () => { clearTimeout(t.v); t.v = setTimeout(() => search(input.value, list, p => { input.value = p.full; list.replaceChildren(); run({kind, product_id: p.id}); }, "view:future-search"), 250); });
      return form.replaceChildren(input, list);
    }
    const items = bagData?.items || [];
    if (!items.length) return form.replaceChildren(h("p", {class: "muted small"}, "В Skin Ritual пока нет средств."), h("a", {class: "pill small", href: "#/pick"}, "Подобрать уход"));
    const sel = h("select", {class: "input", "aria-label": "Средство из коллекции"}, h("option", {value: ""}, "Выберите средство"),
      items.map(i => h("option", {value: i.id, selected: i.id === chosen}, `${i.full} — ${i.schedule}`)));
    const freq = h("select", {class: "input", "aria-label": "Новая частота", hidden: kind !== "frequency"}, FREQ.map(([g, m, l]) => h("option", {value: `${g}:${m}`}, l)));
    const go = btn("Показать прогноз", "pill primary", () => {
      if (!sel.value) return toast("Выберите средство.", "warn");
      chosen = Number(sel.value);
      const [g, m] = freq.value.split(":").map(Number);
      run(kind === "frequency" ? {kind, item_id: chosen, min_gap_days: g, max_per_week: m} : {kind, item_id: chosen});
    });
    form.replaceChildren(h("div", {class: "two"}, sel, freq), go);
  }
  async function run(change) {
    result.classList.add("loading");
    try { draw(await api("/future/simulate", {method: "POST", key: "view:future", body: {profile_id: pid, today: today(), change}}), change); }
    catch (e) { fail(e); }
    result.classList.remove("loading");
  }
  function draw(r, change) {
    const cal = r.calendar;
    const parts = [h("section", {class: "glass panel in"}, h("h2", {}, r.product.full), h("p", {}, r.summary),
      r.fit ? h("div", {class: "note-box " + (["bad", "caution"].includes(r.fit.level) ? "warn" : "info")}, h("span", {}, r.fit.text,
        r.fit.reasons?.length ? h("ul", {class: "small"}, r.fit.reasons.map(x => h("li", {}, x))) : null)) : null,
      r.current ? h("p", {class: "small"}, `Сейчас: ${r.current.schedule}${r.proposed ? ` → станет: ${r.proposed}` : ""}`) : null)];
    parts.push(h("section", {class: "glass panel in"}, h("h2", {}, "Что известно о действии"),
      r.evidence.length ? h("div", {class: "evidence"}, r.evidence.map(e => h("article", {class: "ev" + (e.relevant ? "" : " dim")},
        h("h3", {}, e.title), h("p", {}, e.effect), e.strength?.length ? h("p", {class: "small"}, h("b", {}, "Сила рекомендации для этого вещества: "), e.strength.join("; ")) : null,
        h("p", {class: "small"}, h("b", {}, "Условия: "), e.conditions),
        h("p", {class: "small"}, h("b", {}, "Когда оценивать: "), e.assess_text),
        e.applicability.length ? h("ul", {class: "small"}, e.applicability.map(x => h("li", {}, x))) : null,
        h("p", {class: "muted small"}, `Уровень данных: ${e.level}`), sources(e.sources))))
        : h("p", {class: "muted small"}, "Для этого средства проверенных записей нет — прогноз действия не даю."),
      h("ul", {class: "muted small"}, r.unknown.map(x => h("li", {}, x)))));
    parts.push(h("section", {class: "glass panel in"}, h("h2", {}, `Календарь на ${cal.days} дней`),
      cal.changes.length ? changeList(cal.changes)
        : h("p", {class: "muted small"}, "В календаре ничего не изменится."),
      ...(cal.warnings || []).map(w => h("p", {class: "note-box warn"}, w)),
      change.kind === "add" ? btn("Добавить в Skin Ritual", "pill glow", async () => { if (await addToBag([change.product_id])) { bagData = null; bag.show(); } }) : null,
      change.kind === "remove" ? h("a", {class: "pill small", href: `#/ritual/${change.item_id}`}, "Открыть средство в Skin Ritual") : null,
      change.kind === "frequency" ? btn("Применить частоту", "pill primary", async () => {
        try { await api(`/bag/${change.item_id}`, {method: "PATCH", body: {profile_id: pid, today: today(), min_gap_days: change.min_gap_days, max_per_week: change.max_per_week}});
          toast("Частота изменена, календарь обновлён."); bagData = null; } catch (e) { fail(e); }
      }) : null));
    if (r.checkpoints.length) {
      parts.push(h("section", {class: "glass panel in"}, h("h2", {}, "Контрольные точки"),
        h("p", {class: "muted small"}, "Дата — минимальная длительность исследований. Это повод посмотреть на кожу, а не срок результата."),
        h("ul", {class: "checkpoints"}, r.checkpoints.map(x => h("li", {}, h("b", {}, shortDate(x.date)), " — ", x.title, " ",
          btn("Добавить в Skin Journey", "pill small", async ev => {
            try { await api("/journey/checkpoints", {method: "POST", body: {profile_id: pid, today: today(), date: x.date, title: x.title.slice(0, 200), evidence_id: x.evidence_id}});
              ev.target.disabled = true; ev.target.textContent = "Добавлено ✓"; } catch (e) { fail(e); }
          }))))));
    }
    result.replaceChildren(...parts);
  }
  async function reference() {
    if (refLoaded) return;
    try {
      const r = await api("/future/evidence", {key: "view:evidence"});
      $("#evidence").replaceChildren(...r.entries.map(e => h("details", {class: "ev"}, h("summary", {}, e.title),
        h("p", {}, e.effect), h("p", {class: "small"}, h("b", {}, "Условия: "), e.conditions),
        e.concentration ? h("p", {class: "small"}, h("b", {}, "Концентрации в исследованиях: "), e.concentration) : null,
        h("p", {class: "small"}, h("b", {}, "Когда оценивать: "), e.assess_text), e.caution ? h("p", {class: "small note-box warn"}, e.caution) : null,
        h("p", {class: "muted small"}, `Уровень данных: ${e.level}`), sources(e.sources))));
      refLoaded = true;
    } catch (e) { fail(e); }
  }
  return {
    async show(arg, params) {
      reference();
      try { bagData = await api("/bag", {key: "view:future-bag", query: {profile_id: pid, today: today()}}); } catch (e) { fail(e); }
      const item = Number(params.get("item")), product = Number(params.get("product"));
      if (item) { kind = "frequency"; chosen = item; }
      drawForm();
      if (product) { kind = "add"; drawForm(); run({kind, product_id: product}); }
    },
  };
})();

// ---------------------------------------------------------------- навигация
const ritual = {show(arg, params) { diary.show(arg, params); bag.show(arg); }};
const views = {"": chat, lab, ritual, pick, future, journey};
const LEGACY = {analysis: "lab", bag: "ritual", diary: "ritual", progress: "journey"};
function route() {
  const [path, qs] = location.hash.replace(/^#\/?/, "").split("?");
  let [name, arg] = path.split("/");
  if (name in LEGACY) { history.replaceState(null, "", `#/${LEGACY[name]}${arg && LEGACY[name] !== "ritual" || name === "bag" && arg ? "/" + arg : ""}${qs ? "?" + qs : ""}`); name = LEGACY[name]; }
  const key = name in views ? name : "";
  abortViews();
  document.querySelectorAll("[data-view]").forEach(s => { s.hidden = s.dataset.view !== key; });
  const tab = document.querySelector(`[data-view="${key}"]`)?.dataset.tab || key;
  document.querySelectorAll("[data-route]").forEach(a => (a.dataset.route === tab ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current")));
  views[key].show(arg, new URLSearchParams(qs || ""));
  if (name === "onboarding") onboarding();
  if (key !== "") scrollTo({top: 0});
}
addEventListener("hashchange", route);

(async () => {
  await loadProfile();
  route();
  refreshStatus();
  if (!profile.onboarded) onboarding();
})();
