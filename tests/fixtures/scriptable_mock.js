// Führt das Scriptable-Skript eines Widgets ohne iPhone aus: bildet nach, was das Skript von
// Scriptable benutzt, und gibt aus, was es ins Widget geschrieben hätte.
//
//   node scriptable_mock.js <skript.js> '<szenario als JSON>'
//
// Szenario: {"status": 200, "body": {...}}   Antwort des Hubs
//           {"fail": true}                     keine Verbindung
//           "cache": {...}                     vorher gemerkte Antwort (optional)
// Ausgabe:  {"texts": [...], "images": n, "url": ..., "cache": <gemerkt oder null>, "presented": ...}
const fs = require("fs");
const source = fs.readFileSync(process.argv[2], "utf8");
const scenario = JSON.parse(process.argv[3] || "{}");

const files = {};
if (scenario.cache) files["/docs/" + (source.match(/homelab-hub-\d+\.json/) || ["x"])[0]] = JSON.stringify(scenario.cache);
const out = { texts: [], images: 0, url: null, presented: null, requests: [] };

const text = (value) => { out.texts.push(String(value)); return {}; };
class ListWidget {
  addText(value) { return text(value); }
  addStack() { return { addText: text, addSpacer() {}, centerAlignContent() {} }; }
  addImage() { out.images += 1; return { centerAlignImage() {} }; }
  addSpacer() {}
  setPadding() {}
  set url(value) { out.url = value; }
  async presentSmall() { out.presented = "small"; }
  async presentMedium() { out.presented = "medium"; }
  async presentLarge() { out.presented = "large"; }
}
class Color {
  constructor(hex, alpha) {
    if (!/^#[0-9a-f]{6}$/i.test(hex)) throw new Error("ungültige Farbe: " + hex);
    this.hex = hex; this.alpha = alpha === undefined ? 1 : alpha;
  }
  static dynamic(light, dark) { return { light, dark }; }
  static white() { return new Color("#ffffff"); }
}
const fontNames = ["systemFont", "semiboldSystemFont", "mediumSystemFont", "boldRoundedSystemFont"];
const Font = Object.fromEntries(fontNames.map((name) => [name, (size) => {
  if (!(size > 0)) throw new Error("Schriftgröße fehlt");
  return { name, size };
}]));
class DrawContext {
  addPath() {} setFillColor() {} fillPath() {} setStrokeColor() {} strokePath() {} setLineWidth() {}
  setTextColor() {} setFont() {} setTextAlignedCenter() {} drawTextInRect() {}
  getImage() { return {}; }
}
class Path { addRoundedRect() {} addLines() {} }
class Size { constructor(w, h) { this.width = w; this.height = h; } }
class Rect {}
class Point {}
class LinearGradient {}
class Request {
  constructor(url) { this.url = url; this.headers = {}; this.response = {}; }
  async loadJSON() {
    out.requests.push({ url: this.url, authorization: this.headers.Authorization });
    if (scenario.fail) throw new Error("The request timed out.");
    this.response = { statusCode: scenario.status };
    return scenario.body;
  }
}
const FileManager = { local: () => ({
  documentsDirectory: () => "/docs",
  joinPath: (a, b) => a + "/" + b,
  fileExists: (p) => p in files,
  readString: (p) => files[p],
  writeString: (p, value) => { files[p] = value; },
  remove: (p) => { delete files[p]; },
}) };
const Script = { setWidget() { out.presented = "widget"; }, complete() {} };
const config = { runsInWidget: scenario.inApp ? false : true, widgetFamily: scenario.family || "small" };

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction("ListWidget", "Color", "Font", "DrawContext", "Path", "Size", "Rect", "Point",
  "LinearGradient", "Request", "FileManager", "Script", "config", source);
run(ListWidget, Color, Font, DrawContext, Path, Size, Rect, Point, LinearGradient, Request, FileManager, Script, config)
  .then(() => {
    const kept = Object.values(files)[0];
    out.cache = kept ? JSON.parse(kept) : null;
    console.log(JSON.stringify(out));
  })
  .catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
