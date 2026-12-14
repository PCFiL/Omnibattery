"""Execute the actual panel in Node: unknown values and stale forecasts matter."""
import shutil
import subprocess

import pytest


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node is required for the frontend behaviour test")
def test_observation_panel_renders_unknown_negative_and_phase_estimates_safely():
    runner = r'''
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this._text = ""; this.hidden = false; this.classList = { add() {} }; }
  appendChild(el) { this.children.push(el); return el; }
  replaceChildren(...items) { this.children = items; this._text = ""; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(x => x.textContent).join(" "); }
}
const elements = new Map();
const context = { HTMLElement: class {}, document: { createElement: tag => new Element(tag) },
  customElements: { get: key => elements.get(key), define: (key, cls) => elements.set(key, cls) },
  console, Intl, Date };
const source = fs.readFileSync("custom_components/omnibattery/frontend/marstek-panel.js", "utf8")
  .replace(/^import .*;\s*$/mg, "")
  .replaceAll("import.meta.url", JSON.stringify("https://example.invalid/panel.js"));
vm.runInNewContext(source, context);
const Panel = elements.get("marstek-venus-panel");
const panel = Object.create(Panel.prototype);
panel._r = {}; panel._lang = () => "fr-FR";
panel._hass = { config: { currency: "EUR", time_zone: "Europe/Paris" },
  callService: () => { throw new Error("An observation attempted a control write"); } };
panel._dateTimeOptions = options => ({...options, timeZone: "Europe/Paris"});
const states = {};
panel._index = () => ({ byKey: states }); panel._stateFor = (index, key) => index[key];
panel._buildObservationCard("savings"); panel._buildObservationCard("weeklyOutlook");
const sensor = (state, attributes = {}) => ({state, attributes});
states.system_daily_savings = sensor("unknown", {unit_of_measurement: "EUR", accounting: {status: "missing_import_price", covered_s: 0}});
states.system_daily_cost = sensor("unavailable");
states.system_daily_cost_without_battery = sensor("");
let model = panel._observationsModel();
assert.equal(model.savings.paid, null); assert.equal(model.savings.without, null); assert.equal(model.savings.battery, null);
panel._patchObservations();
assert.ok(panel._r.savings.body.textContent.includes("—"));
assert.ok(panel._r.savings.body.textContent.includes("Prix ou mesures incomplets"));

states.system_daily_savings = sensor("-0.50", {unit_of_measurement: "EUR", since: "2026-12-14",
  accounting: {status: "ok", covered_s: 3600, solar_covered_s: 0, export_valuation: "unknown"}});
states.system_daily_cost = sensor("1.50"); states.system_daily_cost_without_battery = sensor("1.00");
states.system_daily_solar_savings = sensor("unknown");
states.system_savings_history = sensor("-0.50", {months: [{month: "2026-12", paid: 1.5, without: 1, battery: -0.5, solar: null, coverage: {covered_s: 3600}}]});
model = panel._observationsModel();
assert.equal(model.savings.battery, -0.5); assert.equal(model.savings.solar, null);
panel._patchObservations();
assert.ok(panel._r.savings.body.textContent.includes("0,50"));
assert.ok(panel._r.savings.body.textContent.includes("Tarif de vente absent"));
assert.ok(panel._r.savings.body.textContent.includes("Mois calendaires"));

states.weekly_full_charge = sensor("charging", {solar_outlook: {state: "estimate", updated_at: new Date().toISOString(),
  reason: "phase_solar_distribution_unknown", energy_needed_kwh: 4, net_solar_kwh: 5,
  phases: {L1: {energy_needed_kwh: 1}, L2: {energy_needed_kwh: 2}, L3: {energy_needed_kwh: 1}}}});
panel._patchObservations();
assert.ok(panel._r.weeklyOutlook.body.textContent.includes("disponibilité sur chaque phase non établie"));
assert.ok(panel._r.weeklyOutlook.body.textContent.includes("L2"));
assert.ok(panel._r.weeklyOutlook.body.textContent.includes("2,00 kWh"));

// Home Assistant retains old attributes on unavailable states. They cannot
// continue to advertise a recent 100% reading or an old solar forecast.
states.weekly_full_charge = sensor("unavailable", {solar_outlook: {state: "already_full", updated_at: new Date().toISOString(), energy_needed_kwh: 0}});
panel._patchObservations();
assert.ok(panel._r.weeklyOutlook.body.textContent.includes("Données insuffisantes"));
assert.ok(!panel._r.weeklyOutlook.body.textContent.includes("SOC à 100 %"));
states.weekly_full_charge = sensor("charging", {solar_outlook: {state: "already_full", updated_at: "2020-01-01T00:00:00Z"}});
assert.equal(panel._observationsModel().weekly.state, "unknown");

states.weekly_full_charge = sensor("disabled", {solar_outlook: {state: "inactive", reason: "feature_disabled", updated_at: new Date().toISOString()}});
panel._patchObservations();
assert.ok(panel._r.weeklyOutlook.body.textContent.includes("Charge hebdomadaire désactivée"));
assert.ok(!panel._r.weeklyOutlook.body.textContent.includes("Hors du créneau"));
console.log("Actual panel: unknown, negative savings, month coverage, phase uncertainty, stale and disabled diagnostics passed");
'''
    result = subprocess.run([NODE, "-e", runner], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
