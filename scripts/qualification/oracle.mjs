import assert from 'node:assert/strict';
import path from 'node:path';
import {pathToFileURL} from 'node:url';

const {default: escape} = await import(pathToFileURL(path.resolve("index.js")));
const mode = process.argv[2];
let assertions = 0;
for (const invalid of [undefined, null, 2, {}, []]) {
    assert.throws(() => escape(invalid), {name: 'TypeError', message: 'Expected a string'});
    assertions++;
}
const characters = [..."\\ ^ $ * + ? . ( ) | { } [ ] - 🦄 क 猫 ß", "\n", "\r", "\u2028", "\u2029"];
for (const first of characters) {
    for (const second of characters) {
        const input = first + second;
        const expected = Array.from(input, ch => {
            if (ch === "-") return "\\x2d";
            if ("\\^$*+?.()|{}[]".includes(ch)) return "\\" + ch;
            if (mode === "line-breaks" && /[\r\n\u2028\u2029]/.test(ch)) {
                return "\\u" + ch.codePointAt(0).toString(16).padStart(4, "0");
            }
            return ch;
        }).join("");
        assert.equal(escape(input), expected);
        assert(new RegExp("^" + escape(input) + "$", "u").test(input));
        assertions += 2;
    }
}
if (mode === "docs") {
    assert(new RegExp(escape('a-b'), 'u').test('a-b'));
    assertions++;
}
console.log(JSON.stringify({assertions}));
