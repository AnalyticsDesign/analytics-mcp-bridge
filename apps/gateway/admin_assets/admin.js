"use strict";

const api = "/api/admin/v1";
const csrf = document.querySelector('meta[name="bridge-csrf"]').content;
const notice = document.querySelector("#notice");
const retry = document.querySelector("#retry");
const navigation = Array.from(document.querySelectorAll("nav a"));
const labels = {
  user: "一般利用者", admin: "管理者", active: "利用中", suspended: "停止中", invited: "招待済み",
};
const errors = {
  LAST_ADMIN: "最後の管理者は停止・降格できません。",
  REVISION_CONFLICT: "別の操作で更新されました。最新の状態を確認してください。",
  VERSION_UNAVAILABLE: "定型SQLの公開版が更新されました。現在の版を指定してください。",
  INVITATION_EXISTS: "このメールアドレスは登録済みです。",
  BINDING_REQUIRED: "Googleアカウントの本人確認が済んでいません。",
  FORBIDDEN: "管理権限を確認できません。再ログインしてください。",
  UNAUTHENTICATED: "ログイン期限が切れました。再ログインしてください。",
  INVALID_CURSOR: "一覧の続きの有効期限が切れました。画面を再読み込みしてください。",
  INVALID_DEFINITION: "定義書の形式または内容を確認してください。",
  INVALID_ARGUMENT: "入力内容を確認してください。",
  DOCUMENT_TOO_LARGE: "ファイルサイズの上限は256 KiBです。",
  UPSTREAM_UNAVAILABLE: "GA4との通信に失敗しました。",
};
let activePanel;
let navigationVersion = 0;
let pending;
let sending = false;

function message(text, error = false) {
  notice.textContent = text;
  notice.toggleAttribute("data-error", error);
  notice.hidden = !text;
}

function element(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text, callback, secondary = false) {
  const node = element("button", text);
  node.type = "button";
  if (secondary) node.className = "secondary";
  node.addEventListener("click", callback);
  return node;
}

function table(headers, rows, emptyText) {
  if (rows.length === 0) return element("p", emptyText);
  const node = element("table");
  const heading = node.createTHead().insertRow();
  for (const text of headers) {
    const cell = element("th", text);
    cell.scope = "col";
    heading.append(cell);
  }
  const body = node.createTBody();
  for (const row of rows) {
    const target = body.insertRow();
    for (const [index, value] of row.entries()) {
      const cell = target.insertCell();
      cell.dataset.label = headers[index];
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
    }
  }
  return node;
}

function actions(...children) {
  const row = element("div");
  row.className = "actions";
  row.append(...children);
  return row;
}

async function request(path, options) {
  const result = await fetch(api + path, {
    credentials: "same-origin", redirect: "error", ...options,
  });
  const envelope = await result.json();
  if (!result.ok) {
    const code = envelope.error?.code;
    const failure = new Error(errors[code] || ("操作に失敗しました。" + (code ? " " + code : "")));
    failure.status = result.status;
    failure.code = code;
    failure.details = envelope.error?.details;
    throw failure;
  }
  return envelope.data;
}

async function finishMutation() {
  if (!pending || sending) return;
  sending = true;
  retry.hidden = true;
  const {path, method, body, key, onSuccess} = pending;
  let response;
  try {
    response = await request(path, {
      method, body, signal: AbortSignal.timeout(25_000),
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf, "Idempotency-Key": key},
    });
    pending = undefined;
  } catch (error) {
    if (!error.status || error.status >= 500) {
      message("結果を確認できませんでした。同じ操作の結果を確認してください。", true);
      retry.hidden = false;
    } else {
      pending = undefined;
      const details = (error.details || []).map(detail => [detail.json_pointer ?? detail.pointer, detail.message].filter(Boolean).join(" ")).join(" / ");
      if (error.code === "REVISION_CONFLICT") await refresh();
      message(error.message + (details ? " " + details : ""), true);
    }
    return;
  } finally {
    sending = false;
  }
  message("変更を保存しました。");
  try {
    if (onSuccess) await onSuccess(response);
    else await refresh();
  } catch (error) {
    message("変更は保存されましたが、画面を更新できませんでした。" + error.message, true);
  }
}

function mutate(path, method, body, onSuccess, key = crypto.randomUUID()) {
  if (pending) {
    message("実行中の操作の結果を確認してください。", true);
    return;
  }
  pending = {path, method, body: typeof body === "string" ? body : JSON.stringify(body),
             key, onSuccess};
  void finishMutation();
}

retry.addEventListener("click", finishMutation);

function more(path, token) {
  const url = new URL(api + path, location.origin);
  url.searchParams.set("page_token", token);
  return url.pathname.slice(api.length) + url.search;
}

async function paged({target, path, field, version, headings, makeRow, empty}) {
  const box = document.querySelector(target);
  let rows = [];
  async function load(url) {
    const data = await request(url);
    if (version !== navigationVersion) return;
    rows = rows.concat(data[field]);
    box.replaceChildren(table(headings, rows.map(makeRow), empty));
    if (data.next_page_token) {
      const next = button("続きを表示", async () => {
        next.disabled = true;
        try {
          await load(more(path, data.next_page_token));
        } catch (error) {
          message(error.message, true);
          next.disabled = false;
        }
      }, true);
      box.append(next);
    }
  }
  box.replaceChildren(element("p", "読み込み中…"));
  try { await load(path); }
  catch (error) {
    if (version === navigationVersion) box.replaceChildren(element("p", error.message));
  }
}

document.querySelector("#invite").addEventListener("submit", event => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(event.currentTarget));
  mutate("/users", "POST", fields, async () => {
    document.querySelector("#invite").reset();
    await refresh();
  });
});

function userRow(user) {
  const role = user.role === "admin" ? "user" : "admin";
  const path = "/users/" + encodeURIComponent(user.id);
  const changeRole = button(labels[role] + "に変更", () => {
    if (confirm(user.email + " の役割を変更しますか？")) {
      mutate(path, "PATCH", {expected_revision: user.revision, role});
    }
  }, true);
  const status = user.status === "suspended" ? "active" : "suspended";
  const toggle = button(status === "active" ? "利用を再開" : "利用を停止", () => {
    if (confirm(user.email + " の利用状態を変更しますか？")) {
      mutate(path, "PATCH", {expected_revision: user.revision, status});
    }
  }, true);
  return [user.email, labels[user.role], labels[user.status], actions(changeRole, toggle)];
}

function bindingRow(candidate) {
  function change(decision, title) {
    return button(title, () => {
      if (confirm(candidate.email + " の本人確認候補を" + title + "しますか？")) {
        mutate("/identity-bindings/" + encodeURIComponent(candidate.candidate_id) + "/" + decision,
               "POST", {expected_user_revision: candidate.user_revision});
      }
    }, decision === "reject");
  }
  const identity = actions(element("span", candidate.issuer), element("span", candidate.sub));
  return [candidate.email, identity, new Date(candidate.created_at).toLocaleString("ja-JP"),
          actions(change("approve", "承認"), change("reject", "拒否"))];
}

function users(version) {
  return Promise.all([
    paged({target: "#user-list", path: "/users", field: "users", version,
           headings: ["メールアドレス", "役割", "状態", "操作"], makeRow: userRow, empty: "利用者はいません。"}),
    paged({target: "#binding-list", path: "/identity-bindings", field: "identity_bindings", version,
           headings: ["メールアドレス", "Googleの識別情報", "検出日時", "操作"],
           makeRow: bindingRow, empty: "確認待ちの利用者はいません。"}),
  ]);
}

function publicationRow(resource, candidate = false) {
  const id = resource.resource_ref.external_id.split("/")[1];
  const label = resource.published ? "公開中" : "非公開";
  const title = resource.published ? "公開を解除" : "全利用者に公開";
  const change = button(title, () => {
    if (confirm(resource.display_name + "（" + id + "）を「" + title + "」しますか？")) {
      mutate("/resources/ga4-main/ga4_property/" + encodeURIComponent(id), "PUT",
             {published: !resource.published, expected_revision: resource.revision ?? 0});
    }
  }, resource.published);
  return [resource.display_name, id, candidate ? (resource.account_name || "—") : label, change];
}

function resources(version) {
  return Promise.all([
    paged({target: "#publication-list", path: "/resources", field: "resources", version,
           headings: ["プロパティ", "ID", "状態", "操作"], makeRow: resource => publicationRow(resource),
           empty: "公開台帳に登録されたプロパティはありません。"}),
    paged({target: "#candidate-list", path: "/resource-candidates", field: "resource_candidates", version,
           headings: ["プロパティ", "ID", "GA4アカウント", "操作"],
           makeRow: resource => publicationRow(resource, true), empty: "閲覧できる候補はありません。"}),
  ]);
}

async function connections(version) {
  const box = document.querySelector("#connection-list");
  try {
    const data = await request("/connections");
    if (version !== navigationVersion) return;
    const form = document.querySelector("#connection-register");
    form.hidden = !data.profiles.length;
    form.elements.profile.replaceChildren(...data.profiles.map(name => new Option(name, name)));
    const rows = data.connections.map(entry => {
      const change = button(entry.enabled ? "無効にする" : "有効にする", () =>
        mutate("/connections/" + encodeURIComponent(entry.id), "PUT",
               {enabled: !entry.enabled, expected_revision: entry.revision}));
      return [entry.id, entry.kind, entry.enabled ? "有効" : "無効", change];
    });
    box.replaceChildren(table(["接続", "種類", "状態", "操作"], rows, ""));
    for (const entry of data.connections.filter(item => item.kind === "bigquery")) {
      const path = "/connections/" + encodeURIComponent(entry.id) + "/views";
      const scope = await request(path);
      if (version !== navigationVersion) return;
      const viewRows = scope.views.map(view => {
        const published = scope.published_views.includes(view);
        const change = button(published ? "公開を解除" : "公開する", () =>
          mutate(path, "PUT", {view, published: !published, expected_revision: scope.scope_revision}));
        return [view, published ? "公開中" : "非公開", change];
      });
      box.append(element("h2", entry.id + " の公開ビュー"),
                 table(["ビュー", "状態", "操作"], viewRows, "登録されたビューはありません。"));
      if (scope.acl_state === "pending") box.append(element("p", "権限の照合中です。自由SQLの受付を停止しています。"));
    }
  } catch (error) {
    if (version === navigationVersion) box.replaceChildren(element("p", error.message));
  }
}

document.querySelector("#connection-register").addEventListener("submit", event => {
  event.preventDefault();
  const data = new FormData(event.currentTarget);
  mutate("/connections", "POST", {id: data.get("id"), profile: data.get("profile")});
});

let companyRows = [];
document.querySelector("#company-save").addEventListener("submit", event => {
  event.preventDefault();
  const input = new FormData(event.currentTarget);
  const id = input.get("company_id");
  const previous = companyRows.find(row => row.id === id);
  mutate("/companies/" + encodeURIComponent(id), "PUT",
         {name: input.get("name"), expected_revision: previous?.revision ?? 0});
});

async function companies(version) {
  const box = document.querySelector("#company-memberships");
  try {
    const rows = [];
    let cursor;
    let published;
    do {
      const page = await request("/companies?page_size=100" + (cursor ? "&page_token=" + encodeURIComponent(cursor) : ""));
      if (version !== navigationVersion) return;
      rows.push(...page.companies);
      published = page.published;
      cursor = page.next_page_token;
    } while (cursor);
    companyRows = rows;
    box.replaceChildren();
    const key = ref => [ref.connection_id, ref.kind, ref.external_id].join("/");
    if (!rows.length) box.append(element("p", "登録された会社はありません。"));
    for (const row of rows) {
      const members = new Set(row.resources.map(key));
      const choices = new Map([...published, ...row.resources].map(ref => [key(ref), ref]));
      const list = Array.from(choices, ([id, ref]) => {
        const linked = members.has(id);
        const change = button(linked ? "関連を解除" : "関連付ける", () =>
          mutate("/companies/" + encodeURIComponent(row.id) + "/resources", "PUT",
                 {resource: ref, linked: !linked, expected_revision: row.revision}));
        return [ref.connection_id, ref.external_id, linked ? "関連あり" : "未関連", change];
      });
      box.append(element("h2", row.name + "（" + row.id + "）"),
                 table(["接続", "リソース", "関連", "操作"], list, "対象のリソースはありません。"));
    }
  } catch (error) {
    if (version === navigationVersion) box.replaceChildren(element("p", error.message));
  }
}

const queryForm = document.querySelector("#query-editor");
const queryResult = document.querySelector("#query-result");
let queryRevision;
let previewAttempt;

function queryPath() {
  const fields = queryForm.elements;
  if (!fields.connection.value || !fields.query_id.reportValidity()) return null;
  return "/connections/" + encodeURIComponent(fields.connection.value) + "/queries/" +
    encodeURIComponent(fields.query_id.value);
}

async function queries(version) {
  try {
    const data = await request("/connections");
    if (version !== navigationVersion) return;
    const select = queryForm.elements.connection;
    const previous = select.value;
    select.replaceChildren(...data.connections.filter(row => row.kind === "bigquery")
      .map(row => new Option(row.id, row.id)));
    if (Array.from(select.options).some(option => option.value === previous)) select.value = previous;
  } catch (error) {
    message(error.message, true);
  }
}

document.querySelector("#query-open").addEventListener("click", async () => {
  const path = queryPath();
  if (!path) return;
  try {
    const row = await request(path);
    if (path !== queryPath()) return;
    queryRevision = {path, ...row};
    const fields = queryForm.elements;
    fields.description.value = row.draft.description;
    fields.sql.value = row.draft.sql;
    fields.parameters.value = JSON.stringify(row.draft.parameters, null, 2);
    queryResult.textContent = "ドラフト " + row.draft_version + " ／ 公開版 " + (row.published_version || "未公開");
  } catch (error) {
    message(error.message, true);
  }
});

queryForm.addEventListener("submit", event => {
  event.preventDefault();
  const path = queryPath();
  if (!path) return;
  const fields = queryForm.elements;
  try {
    const body = {sql: fields.sql.value, description: fields.description.value,
                  parameters: JSON.parse(fields.parameters.value),
                  expected_revision: queryRevision?.path === path ? queryRevision.revision : 0};
    mutate(path, "PUT", body, row => {
      queryRevision = {path, ...row};
      queryResult.textContent = "保存したドラフト " + row.draft_version;
    });
  } catch (error) {
    message("パラメータ型をJSONで入力してください。", true);
  }
});

function savedDraft(action) {
  const path = queryPath();
  if (!path || queryRevision?.path !== path) {
    message("ドラフトを保存するか、保存済みの版を開いてください。", true);
    return;
  }
  if (action === "unpublish") {
    if (!queryRevision.published_version) {
      message("この定型SQLは公開されていません。");
      return;
    }
    if (!confirm("定型SQLと、このSQLに紐づく定義書の公開を解除しますか？")) return;
  }
  const body = action === "unpublish" ? {} : {version: queryRevision.draft_version};
  if (action === "preview") {
    try { body.values = JSON.parse(queryForm.elements.values.value); }
    catch { message("試行する値をJSONで入力してください。", true); return; }
  } else {
    body.expected_revision = queryRevision.revision;
  }
  let requestKey;
  if (action === "preview") {
    const signature = JSON.stringify([path, body]);
    if (previewAttempt?.signature !== signature) previewAttempt = {signature, key: crypto.randomUUID()};
    requestKey = previewAttempt.key;
  }
  mutate(path + "/" + action, "POST", body, row => {
    if (action !== "preview") queryRevision = {path, ...row};
    if (action === "preview") {
      const complete = row.complete === true;
      if (complete) previewAttempt = undefined;
      document.querySelector("#query-preview").textContent = complete ? "保存したドラフトを試行" : "同じ試行の結果を確認";
    }
    queryResult.textContent = JSON.stringify(row, null, 2);
  }, requestKey);
}
document.querySelector("#query-preview").addEventListener("click", () => savedDraft("preview"));
document.querySelector("#query-publish").addEventListener("click", () => savedDraft("publish"));
document.querySelector("#query-unpublish").addEventListener("click", () => savedDraft("unpublish"));

const loaders = {users, companies, connections, queries, resources, definitions, inventory};

async function refresh() {
  const loader = loaders[activePanel];
  if (loader) await loader(++navigationVersion);
}

function navigate() {
  const ids = navigation.map(link => link.hash.slice(1));
  const id = location.hash.slice(1);
  activePanel = ids.includes(id) ? id : "users";
  ++navigationVersion;
  for (const [index, value] of ids.entries()) {
    document.getElementById(value).hidden = value !== activePanel;
    if (value === activePanel) navigation[index].setAttribute("aria-current", "page");
    else navigation[index].removeAttribute("aria-current");
  }
  void refresh();
}

window.addEventListener("hashchange", navigate);

const definitionStream = document.querySelector("#definition-stream");
const definitionPreview = document.querySelector("#definition-preview");
const inventoryProperty = document.querySelector("#inventory-property");
const inventoryPreview = document.querySelector("#inventory-preview");
const toolLabels = {
  ga4_get_custom_definitions: "カスタム定義",
  ga4_list_observed_events: "観測イベント",
};

function option(value, text) {
  const node = element("option", text);
  node.value = value;
  return node;
}

async function textFile(file) {
  if (file.size > 256 * 1024) throw new Error(errors.DOCUMENT_TOO_LARGE);
  try {
    return new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(await file.arrayBuffer());
  } catch {
    throw new Error("UTF-8形式のJSONファイルを指定してください。");
  }
}

async function publishedOptions() {
  let path = "/resources";
  const options = [];
  while (path) {
    const data = await request(path);
    for (const row of data.resources) {
      if (!row.published) continue;
      const id = row.resource_ref.external_id.split("/")[1];
      options.push({id, label: row.display_name + "（" + id + "）"});
    }
    path = data.next_page_token ? more("/resources", data.next_page_token) : null;
  }
  return options;
}

function setOptions(select, options, previous) {
  select.replaceChildren(...options);
  if (options.some(item => item.value === previous)) select.value = previous;
}

function semanticTargetLabel(connection, target) {
  if (!target) return connection + "（接続共通）";
  const kind = target.kind === "bigquery_query" ? "定型SQL" : "ビュー";
  return connection + " ／ " + kind + " " + target.external_id + (target.version ? "（版 " + target.version + "）" : "");
}

async function semanticOptions() {
  const base = "/semantic-streams";
  let path = base;
  const options = [];
  while (path) {
    const data = await request(path);
    for (const row of data.semantic_streams) {
      options.push(option(row.stream_key, semanticTargetLabel(row.connection_id, row.target)));
    }
    path = data.next_page_token ? more(base, data.next_page_token) : null;
  }
  return options;
}

function publicationPath(stream) {
  return "/definition-streams/" + encodeURIComponent(stream) + "/publications";
}

function pretty(value) {
  return element("pre", JSON.stringify(value, null, 2));
}

function expandable(title, node) {
  const details = element("details");
  details.append(element("summary", title), node);
  return details;
}

function timeLabel(value) {
  return value ? new Date(value).toLocaleString("ja-JP") : "—";
}

function showWarnings(items) {
  const list = element("ul");
  for (const item of items) list.append(element("li", [item.json_pointer, item.message].filter(Boolean).join(" ")));
  return list;
}

async function inspectDefinition(version, stream, action) {
  const state = navigationVersion;
  const path = "/definition-versions/" + encodeURIComponent(version);
  const current = await request(publicationPath(stream));
  const detail = await request(path);
  if (state !== navigationVersion) return;
  const doc = detail.document;
  const label = doc.scope ? semanticTargetLabel(doc.connection_id, doc.target) :
    (stream === "company" ? "会社共通" : doc.target.external_id);
  const children = [
    element("h2", action === "rollback" ? "切り戻し内容を確認" : "定義書の内容"),
    element("p", "対象 " + label),
    element("p", "版 " + detail.version_id),
  ];
  if (action) {
    const diff = await request(path + "/preview?expected_revision=" + current.publication_revision);
    if (state !== navigationVersion) return;
    if (diff.target) children.push(element("p", "定義項目 " + diff.entry_count + "件"));
    children.push(element("p", "公開中の版との差分"));
    if (doc.target?.kind === "ga4_property") children.push(element("p", "現在のGA4登録と照合できる項目を表示します。過去の計測状態や定義の意味は別途確認してください。"));
    if (diff.warnings.length) children.push(showWarnings(diff.warnings));
    const groups = [["追加", diff.added], ["削除", diff.removed], ["変更", diff.changed]];
    children.push(table(["種別", "箇所", "変更前", "変更後"], groups.flatMap(([label, changes]) =>
      changes.map(change => [label, change.pointer,
        Object.hasOwn(change, "before") ? pretty(change.before) : "—",
        Object.hasOwn(change, "after") ? pretty(change.after) : "—"])), "差分はありません。"));
    const title = action === "rollback" ? "この版へ切り戻す" : "この版を公開する";
    children.push(element("p", stream === "company"
      ? "会社共通版は全利用者が参照します。非公開プロパティの情報が含まれていないことを確認してください。"
      : "公開した定義書は、対象範囲の登録済み利用者全員が参照できます。"));
    children.push(button(title, () => {
      if (confirm(title + "ことを確定しますか？")) {
        mutate(publicationPath(stream), "POST",
               {version_id: version, expected_revision: diff.base_revision, action});
      }
    }));
  }
  children.push(expandable("JSON本文を表示", pretty(detail.document)));
  definitionPreview.replaceChildren(...children);
  definitionPreview.hidden = false;
}

function showDefinition(version, stream, action) {
  void inspectDefinition(version, stream, action).catch(error => message(error.message, true));
}

document.querySelector("#definition-import").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  try {
    const raw = await textFile(form.elements.file.files[0]);
    mutate("/definition-versions", "POST", raw, async data => {
      form.reset();
      if (activePanel !== "definitions") return;
      const state = ++navigationVersion;
      await definitions(state, data.stream_key);
      if (state !== navigationVersion) return;
      await inspectDefinition(data.version_id, data.stream_key, "publish");
    });
  } catch (error) { message(error.message, true); }
});

async function definitions(version, previous = definitionStream.value) {
  definitionPreview.hidden = true;
  const currentBox = document.querySelector("#definition-current");
  try {
    const [properties, semantic] = await Promise.all([publishedOptions(), semanticOptions()]);
    if (version !== navigationVersion) return;
    setOptions(definitionStream, [option("company", "会社共通"), ...properties.map(prop =>
      option("ga4-main:ga4_property:" + prop.id, prop.label)), ...semantic], previous);
    const stream = definitionStream.value;
    const path = publicationPath(stream);
    const state = await request(path);
    if (version !== navigationVersion) return;
    currentBox.replaceChildren(element("p", state.current_version_id
      ? "現在の公開版 " + state.current_version_id + "（" + timeLabel(state.published_at) + "）"
      : "現在は公開されていません。"));
    if (state.current_version_id) {
      currentBox.append(actions(
        button("現在の版を確認", () => showDefinition(state.current_version_id, stream), true),
        button("定義書の公開を解除", () => {
          if (confirm("定義書の公開を解除しますか？")) {
            mutate(path, "POST", {version_id: null, expected_revision: state.publication_revision, action: "unpublish"});
          }
        }, true)));
    }
    const versionList = "/definition-versions?stream_key=" + encodeURIComponent(stream);
    const imports = paged({target: "#definition-versions", path: versionList, field: "definition_versions", version,
      headings: ["取り込み日時", "版", "状態", "確認"], empty: "取り込み済みの定義書はありません。",
      makeRow: row => {
        const current = row.version_id === state.current_version_id;
        const label = current ? "公開中" : row.published_before ? "公開履歴あり" : "未公開";
        const action = current ? undefined : row.published_before ? "rollback" : "publish";
        return [timeLabel(row.created_at), row.version_id, label,
          button(action === "publish" ? "公開前に確認" : "本文を確認",
                 () => showDefinition(row.version_id, stream, action), true)];
      },
    });
    const actionLabels = {publish: "公開", rollback: "切り戻し", unpublish: "公開解除"};
    await paged({target: "#definition-history", path, field: "publications", version,
      headings: ["改訂", "日時", "操作", "版", "確認・切り戻し"], empty: "公開履歴はありません。",
      makeRow: row => [row.publication_revision, timeLabel(row.published_at), actionLabels[row.action],
        row.version_id || "—", row.version_id
          ? actions(button("本文を確認", () => showDefinition(row.version_id, stream), true),
                    ...(row.version_id === state.current_version_id ? [] :
                      [button("切り戻し内容を確認", () => showDefinition(row.version_id, stream, "rollback"), true)]))
          : "—"],
    });
    await imports;
  } catch (error) {
    if (version === navigationVersion) currentBox.replaceChildren(element("p", error.message));
  }
}

definitionStream.addEventListener("change", refresh);

document.querySelector("#inventory-import").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  try {
    const raw = await textFile(form.elements.file.files[0]);
    const values = {tool_name: form.elements.tool_name.value,
      resource_ref: {connector_id: "ga4-main", kind: "ga4_property",
                     external_id: "properties/" + inventoryProperty.value}};
    const body = JSON.stringify(values).slice(0, -1) + ',"payload":' + raw + "}";
    mutate("/inventory-snapshots", "POST", body, async () => {
      form.elements.file.value = "";
      await refresh();
    });
  } catch (error) { message(error.message, true); }
});

async function showInventory(snapshot) {
  const version = navigationVersion;
  try {
    const data = await request("/inventory-snapshots/" + encodeURIComponent(snapshot));
    if (version !== navigationVersion) return;
    inventoryPreview.replaceChildren(element("h2", "アップロードされた取得記録"),
      element("p", timeLabel(data.created_at) + " · " + toolLabels[data.tool_name]), pretty(data.payload));
    inventoryPreview.hidden = false;
  } catch (error) {
    if (version === navigationVersion) message(error.message, true);
  }
}

async function inventory(version) {
  inventoryPreview.hidden = true;
  const box = document.querySelector("#inventory-history");
  try {
    const previous = inventoryProperty.value;
    const properties = await publishedOptions();
    if (version !== navigationVersion) return;
    setOptions(inventoryProperty, properties.map(prop => option(prop.id, prop.label)), previous);
    const submit = document.querySelector("#inventory-import button");
    submit.disabled = !inventoryProperty.value;
    if (!inventoryProperty.value) {
      box.replaceChildren(element("p", "公開済みのプロパティがありません。"));
      return;
    }
    const path = "/inventory-snapshots?property_id=" + encodeURIComponent(inventoryProperty.value);
    await paged({target: "#inventory-history", path, field: "inventory_snapshots", version,
      headings: ["保存日時", "取得ツール", "操作"], empty: "保存済みの取得記録はありません。",
      makeRow: row => [timeLabel(row.created_at), toolLabels[row.tool_name],
        button("保存内容を確認", () => showInventory(row.snapshot_id), true)],
    });
  } catch (error) {
    if (version === navigationVersion) box.replaceChildren(element("p", error.message));
  }
}

inventoryProperty.addEventListener("change", refresh);

navigate();
