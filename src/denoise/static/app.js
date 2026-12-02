"use strict";

// The page talks only to the HTTP API in spec/denoise-webapp/spec.md.

const $ = (id) => document.getElementById(id);
const form = $("controls");
const fileInput = $("file");
const drop = $("drop");
const filterSelect = $("filter");
const params = $("params");
const apply = $("apply");
const download = $("download");
const busy = $("busy");
const error = $("error");
const compare = $("compare");
const zoomRadios = [...document.querySelectorAll("input[name=zoom]")];

const FILTER_LABELS = {
  median: "Median",
  gaussian: "Gaussian",
  bilateral: "Bilateral",
  nlm: "Non-local means",
};
const PARAM_LABELS = {
  size: "Window size",
  sigma: "Sigma",
  sigma_color: "Colour sigma",
  sigma_spatial: "Spatial sigma",
  h: "Strength (h)",
  patch_size: "Patch size",
  patch_distance: "Search distance",
};

const state = {
  filters: [],
  file: null,
  result: null, // the [field, value] pairs behind the shown filtered preview
  pending: 0,
  generation: 0, // bumped per chosen image so late responses are dropped
};

function updateControls() {
  const working = state.pending > 0;
  apply.disabled = working || !state.file || state.filters.length === 0;
  download.disabled = working || !state.result;
  busy.textContent = working ? "Working…" : "";
  busy.classList.toggle("is-busy", working);
  compare.setAttribute("aria-busy", String(working));
}

// Runs one request. A request made for a chosen image passes that image's
// generation: once another image is chosen, the task's `current()` turns false
// and its late results and errors are dropped. Without one it is always current.
async function run(task, generation = null) {
  const current = () => generation === null || generation === state.generation;
  state.pending += 1;
  error.textContent = "";
  updateControls();
  try {
    await task(current);
  } catch (failure) {
    if (current()) error.textContent = failure.message;
  } finally {
    state.pending -= 1;
    updateControls();
  }
}

async function request(url, data) {
  let response;
  try {
    response = await fetch(url, data ? { method: "POST", body: data } : undefined);
  } catch {
    throw new Error("Could not reach the server. Check that it is still running.");
  }
  if (!response.ok) {
    let message = `The server answered ${response.status} ${response.statusText}.`;
    try {
      const body = await response.json();
      if (body && body.error) message = body.error;
    } catch {
      // Not JSON: keep the status line.
    }
    throw new Error(message);
  }
  return response;
}

function stepFor(p) {
  return p.type === "odd integer" ? 2 : p.type === "integer" ? 1 : "any";
}

function make(tag, props) {
  return Object.assign(document.createElement(tag), props);
}

function renderParams() {
  const filter = state.filters.find((f) => f.name === filterSelect.value);
  params.replaceChildren();
  for (const p of filter ? filter.params : []) {
    const id = `param-${p.name}`;
    const limits = { min: p.min, max: p.max, step: stepFor(p), value: p.default };
    const label = make("label", { htmlFor: id, id: `${id}-label`, textContent: PARAM_LABELS[p.name] || p.name });
    const hint = make("span", {
      className: "hint",
      id: `${id}-hint`,
      textContent: `${p.min}–${p.max}${p.type === "odd integer" ? ", odd" : ""}`,
    });
    const number = make("input", { type: "number", id, name: p.name, required: true, ...limits });
    number.setAttribute("aria-describedby", hint.id);
    number.addEventListener("input", markStale);
    const row = make("div", { className: "param" });
    row.append(make("div", { className: "param-head" }));
    row.firstChild.append(label, hint, number);
    params.append(row);
  }
}

function currentFields() {
  const fields = [["filter", filterSelect.value]];
  for (const input of params.querySelectorAll("input[type=number]")) {
    fields.push([input.name, input.value]);
  }
  return fields;
}

function describe(fields) {
  const [[, filter], ...rest] = fields;
  const values = rest.map(([name, value]) => `${name} ${value}`).join(", ");
  return `${FILTER_LABELS[filter] || filter} · ${values}`;
}

function markStale() {
  if (state.result) $("filtered-meta").textContent = "Settings changed. Apply to update.";
}

const shown = {};
function show(which, blob, meta) {
  const img = $(`${which}-img`);
  if (shown[which]) URL.revokeObjectURL(shown[which]);
  shown[which] = blob ? URL.createObjectURL(blob) : null;
  $(which).classList.toggle("has-image", Boolean(blob));
  $(`${which}-meta`).textContent = meta || "";
  if (blob) img.src = shown[which];
  else img.removeAttribute("src");
}

function chooseFile(file) {
  if (!file) return;
  const generation = ++state.generation;
  state.file = file;
  state.result = null;
  showFileName(file.name);
  show("original", null);
  show("filtered", null);
  run(async (current) => {
    const body = new FormData();
    body.append("image", file);
    try {
      const response = await request("/api/preview", body);
      const blob = await response.blob();
      if (current()) show("original", blob);
    } catch (failure) {
      if (current()) {
        state.file = null;
        showFileName(null);
      }
      throw failure;
    }
  }, generation);
}

function showFileName(name) {
  $("file-name").textContent = name || "Choose an image";
  $("drop-action").textContent = name ? "Choose or drop another" : "or drop one here";
}

function upload(fields) {
  const body = new FormData();
  body.append("image", state.file);
  for (const [name, value] of fields) body.append(name, value);
  return body;
}

// RFC 6266: a UTF-8 filename* (with any language tag) wins over plain filename.
// Each parameter value is a token or a quoted string, in which \x stands for x.
function filenameFrom(header) {
  const values = {};
  const parameter = /;\s*([^\s=;]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s;]*))/g;
  for (const [, name, quoted, token] of (header || "").matchAll(parameter)) {
    values[name.toLowerCase()] ??= quoted === undefined ? token : quoted.replace(/\\(.)/g, "$1");
  }
  const encoded = /^utf-8'[^']*'(.+)$/i.exec(values["filename*"] || "");
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch {
      // Fall through to the plain form.
    }
  }
  return values.filename || null;
}

function save(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = make("a", { href: url });
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function applyZoom() {
  const zoom = Number(zoomRadios.find((radio) => radio.checked).value);
  compare.dataset.zoom = String(zoom);
  for (const img of compare.querySelectorAll("img")) {
    // 1:1 means one image pixel per device pixel.
    img.style.width = zoom && img.naturalWidth ? `${(img.naturalWidth * zoom) / devicePixelRatio}px` : "";
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (apply.disabled) return;
  const fields = currentFields();
  run(async (current) => {
    const body = upload(fields);
    body.set("output", "preview");
    const response = await request("/api/denoise", body);
    const blob = await response.blob();
    if (!current()) return;
    state.result = fields;
    show("filtered", blob, describe(fields));
  }, state.generation);
});

download.addEventListener("click", () => {
  const fields = state.result;
  const file = state.file;
  // The download is saved even if another image is chosen meanwhile: the user asked
  // for it, and its file and name belong to the image it was made from. Only its
  // errors are scoped to the current image.
  run(async () => {
    const response = await request("/api/denoise", upload(fields));
    const blob = await response.blob();
    const ext = /\.tiff?$/i.test(file.name) ? ".tif" : ".png";
    const fallback = `${file.name.replace(/\.[^.]*$/, "")}_${fields[0][1]}${ext}`;
    save(blob, filenameFrom(response.headers.get("Content-Disposition")) || fallback);
  }, state.generation);
});

fileInput.addEventListener("change", () => {
  chooseFile(fileInput.files[0]);
  // Otherwise picking the same file again, say after a drop, fires no change event.
  fileInput.value = "";
});
for (const type of ["dragenter", "dragover"]) {
  drop.addEventListener(type, (event) => {
    event.preventDefault();
    drop.classList.add("is-over");
  });
}
for (const type of ["dragleave", "drop"]) {
  drop.addEventListener(type, () => drop.classList.remove("is-over"));
}
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  chooseFile(event.dataTransfer.files[0]);
});
// A file dropped beside the drop area must not navigate away from the page.
for (const type of ["dragover", "drop"]) window.addEventListener(type, (event) => event.preventDefault());

filterSelect.addEventListener("change", () => {
  renderParams();
  markStale();
});
for (const radio of zoomRadios) radio.addEventListener("change", applyZoom);
for (const img of compare.querySelectorAll("img")) img.addEventListener("load", applyZoom);
$("original-img").addEventListener("load", (event) => {
  const { naturalWidth: width, naturalHeight: height } = event.target;
  $("original-meta").textContent = `${state.file.name} · ${width} × ${height} px`;
});

// At 1:1 and 2:1 both views scroll together so the same pixels stay side by side.
const views = [...compare.querySelectorAll(".view")];
for (const view of views) {
  view.addEventListener("scroll", () => {
    for (const other of views) {
      if (other === view) continue;
      if (other.scrollLeft !== view.scrollLeft) other.scrollLeft = view.scrollLeft;
      if (other.scrollTop !== view.scrollTop) other.scrollTop = view.scrollTop;
    }
  });
}

run(async () => {
  const response = await request("/api/filters");
  state.filters = await response.json();
  filterSelect.replaceChildren(
    ...state.filters.map((f) => make("option", { value: f.name, textContent: FILTER_LABELS[f.name] || f.name })),
  );
  filterSelect.disabled = false;
  renderParams();
});
