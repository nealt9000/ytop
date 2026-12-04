import { $, $$ } from "./core.js";

// -- review page: shared copies --------------------------------------------
// The server renders every video that could fall short of some quality choice
// (data-reasons: choice -> reason or null; data-audio-reason: the standard
// audio reason). Here the rows are narrowed to the ones that fall short of
// the quality and audio choices now ticked, and the notices follow the form.

function parse(text, fallback) {
  try {
    return JSON.parse(text);
  } catch {
    return fallback;
  }
}

function join(names) {
  if (names.length < 2) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

function tierLabel(policy) {
  return /^\d+p$/.test(policy) ? policy : "the chosen quality";
}

function setGroup(group, shown) {
  group.hidden = !shown;
  // A hidden notice sends nothing, so its radios fall back to the defaults.
  $$("input", group).forEach((input) => {
    input.disabled = !shown;
  });
}

function initQualityGroup(form, group) {
  const rows = $$("[data-shared-row]", group).map((row) => ({
    row,
    reasons: parse(row.dataset.reasons, {}),
    audio: parse(row.dataset.audioReason, ""),
    owner: parse(row.dataset.owner, ""),
  }));

  function refresh() {
    const policy = (form.querySelector('input[name="policy"]:checked') || {}).value || "";
    const audioOn = Boolean($('input[name="preserve_audio"]', form)?.checked);
    const owners = [];
    let count = 0;
    for (const entry of rows) {
      const parts = [entry.reasons[policy], audioOn ? entry.audio : ""].filter(Boolean);
      entry.row.hidden = parts.length === 0;
      if (parts.length === 0) continue;
      count += 1;
      $("[data-shared-reason]", entry.row).textContent = parts.join(", ");
      if (!owners.includes(entry.owner)) owners.push(entry.owner);
    }
    const tier = tierLabel(policy);
    $("[data-shared-quality-count]", group).textContent = String(count);
    $("[data-shared-quality-noun]", group).textContent = count === 1 ? "video is" : "videos are";
    $("[data-shared-tier]", group).textContent = tier;
    $("[data-shared-upgrade-tier]", group).textContent = tier;
    $("[data-shared-owners]", group).textContent = join(owners);
    $("[data-shared-owners-verb]", group).textContent = owners.length === 1 ? "gets" : "get";
    setGroup(group, count > 0);
  }

  form.addEventListener("change", (event) => {
    const name = event.target && event.target.name;
    if (name === "policy" || name === "preserve_audio") refresh();
  });
  refresh();
}

function initRefreshGroup(form, group) {
  const tick = $('input[name="refresh_existing"]', form);
  if (!tick) return;
  const refresh = () => setGroup(group, tick.checked);
  tick.addEventListener("change", refresh);
  refresh();
}

export function initReviewShared() {
  const form = $("form.download-form");
  if (!form) return;
  const quality = $("[data-shared-quality]", form);
  if (quality) initQualityGroup(form, quality);
  const refresh = $("[data-shared-refresh]", form);
  if (refresh) initRefreshGroup(form, refresh);
}
