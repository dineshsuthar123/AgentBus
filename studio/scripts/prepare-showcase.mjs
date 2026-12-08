import { copyFile, mkdir, readFile, realpath, writeFile } from "node:fs/promises";
import { execFileSync } from "node:child_process";
import path from "node:path";

const studio = path.resolve(import.meta.dirname, "..");
const output = path.join(studio, "showcase-dist");
if (path.relative(output, await realpath(output))) throw new Error("Showcase output cannot be redirected");
for (const [packagePath, name] of [
  ["@fontsource-variable/ibm-plex-sans", "LICENSE-ibm-plex-sans.txt"],
  ["@fontsource/ibm-plex-mono", "LICENSE-ibm-plex-mono.txt"],
]) await copyFile(path.join(studio, "node_modules", packagePath, "LICENSE"), path.join(output, name));

const guides = JSON.parse(await readFile(path.join(studio, "src/workshop/guides.json"), "utf8"));
const shell = await readFile(path.join(output, "index.html"), "utf8");
const escape = (value) => String(value).replace(/[&<>"']/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character]);
await mkdir(path.join(output, "platform"), { recursive: true });
await writeFile(path.join(output, "platform", "index.html"), shell
  .replace(/<title>[^<]*<\/title>/, "<title>Enterprise preview | Syndra</title>")
  .replace(/name="description" content="[^"]*"/, 'name="description" content="Explore agent action governance and verification in the Syndra Enterprise developer preview."')
  .replace('<div id="root"></div>', '<div id="root"><main class="docs-fallback"><h1>Syndra Enterprise preview</h1><p>Apply policy before an agent acts and inspect the resulting evidence.</p><a href="../docs/enterprise-preview/">Read the preview guide</a></main></div>'));
const pages = [{ slug: "", title: "Documentation", summary: "Install Syndra Studio, run a local calculator task, and inspect its evidence.", sections: [] }, ...guides];
const localGuide = (slug, anchor = "") => `${slug ? `../${slug}/` : "../"}${anchor ? `#${anchor}` : ""}`;
for (const page of pages) {
  const directory = path.join(output, "docs", page.slug);
  await mkdir(directory, { recursive: true });
  const content = page.sections.map((section) => `<section id="${escape(section.id)}"><h2><a href="#${escape(section.id)}">${escape(section.title)}</a></h2>${section.paragraphs.map((paragraph) => `<p>${escape(paragraph)}</p>`).join("")}${(section.commands ?? []).map(({ label, text }) => `<h3>${escape(label)}</h3><pre><code>${escape(text)}</code></pre>`).join("")}${section.sample ? `<pre><code>${escape(section.sample)}</code></pre>` : ""}${(section.links ?? []).map(({ text, guide, anchor }) => `<p><a href="${escape(localGuide(guide, anchor))}">${escape(text)}</a></p>`).join("")}${(section.external ?? []).map(({ text, url }) => `<p><a href="${escape(url)}">${escape(text)}</a></p>`).join("")}</section>`).join("");
  const guideLinks = guides.map(({ slug, title }) => `<li><a href="${escape(page.slug ? localGuide(slug) : `${slug}/`)}">${escape(title)}</a></li>`).join("");
  const html = shell.replace(/<title>[^<]*<\/title>/, `<title>${escape(page.title)} | Syndra Docs</title>`)
    .replace(/name="description" content="[^"]*"/, `name="description" content="${escape(page.summary)}"`)
    .replace('<div id="root"></div>', `<div id="root"><main class="docs-fallback"><h1>${escape(page.title)}</h1><p>${escape(page.summary)}</p><nav aria-label="Guides"><ul>${guideLinks}</ul></nav>${content}</main></div>`);
  await writeFile(path.join(directory, "index.html"), html);
}
const options = { cwd: studio, encoding: "utf8", windowsHide: true, stdio: ["ignore", "pipe", "pipe"] };
const commit = execFileSync("git", ["rev-parse", "HEAD"], options).trim();
let dirty = false;
try { execFileSync("git", ["diff", "--quiet", "HEAD", "--"], options); }
catch (error) { if (error.status !== 1) throw error; dirty = true; }
await writeFile(path.join(output, ".nojekyll"), "");
await writeFile(path.join(output, "build.json"), JSON.stringify({ kind: "public-showcase-preview", source_commit: commit, tracked_source_dirty: dirty, control_plane_included: false, backend_hosted: false }, null, 2) + "\n");
