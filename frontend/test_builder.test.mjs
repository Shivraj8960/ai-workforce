import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./builder.js", import.meta.url), "utf8");
const changes = vm.runInNewContext(`${source}\nplanChanges`, { window: { addEventListener() {} } });
const same = (actual, expected) => assert.deepEqual(JSON.parse(JSON.stringify(actual)), expected);

function plan(waits, extra = {}) {
    return {
        objective: "x", expected_deliverables: [], estimated_tokens: 1000 * Object.keys(waits).length,
        estimated_seconds: 60 * Object.keys(waits).length, estimated_cost_micros: null,
        tasks: Object.entries(waits).map(([key, dependencies]) => ({
            key, title: key.toUpperCase(), description: "Do it.", assigned_to: "Writer", dependencies,
            allowed_tools: [], deliverables: [], completion_criteria: ["Done."], review: false, tool: null,
            estimated_tokens: 1000, estimated_seconds: 60, ...extra[key]
        }))
    };
}
const waits = value => Object.fromEntries(value.tasks.map(task => [task.key, [...task.dependencies].sort()]));
const chain = () => plan({ a: [], b: ["a"], c: ["b"] });

test("steps stand one stage behind the last step they wait for", () => {
    same(changes.stages(plan({ d: ["a", "c"], a: [], b: ["a"], c: ["b"] })), [["a"], ["b"], ["c"], ["d"]]);
    same(changes.stages(plan({ a: [], b: [] })), [["a", "b"]]);
    assert.ok(changes.stages(plan({ a: ["b"], b: ["a"], c: ["gone"] })).flat().length === 3);
});

test("a connection never makes a circle, a double or a change to the plan before", () => {
    const before = plan({ a: [], b: ["a"], c: [] });
    same(waits(changes.connect(before, "b", "c")), { a: [], b: ["a"], c: ["b"] });
    same(waits(before), { a: [], b: ["a"], c: [] });
    assert.throws(() => changes.connect(chain(), "c", "a"), /cannot wait for each other/);
    assert.throws(() => changes.connect(chain(), "a", "a"), /itself/);
    assert.throws(() => changes.connect(chain(), "a", "b"), /already waits/);
    assert.throws(() => changes.connect(chain(), "gone", "b"), /no longer/);
    const many = plan(Object.fromEntries([...Array(18).keys()].map(number => [`t${number}`, []])));
    let full = many;
    for (let number = 1; number <= 16; number += 1) full = changes.connect(full, `t${number}`, "t0");
    assert.throws(() => changes.connect(full, "t17", "t0"), /at most 16/);
    same(waits(changes.disconnect(chain(), "a", "b")), { a: [], b: [], c: ["b"] });
});

test("without a step the others keep their order", () => {
    same(waits(changes.remove(chain(), "b")), { a: [], c: ["a"] });
    same(waits(changes.remove(plan({ a: [], b: ["a"], c: ["a", "b"] }), "b")), { a: [], c: ["a"] });
    assert.throws(() => changes.remove(plan({ a: [] }), "a"), /at least one/);
});

test("a plan does not promise a file that no step makes any more", () => {
    const value = plan({ a: [], b: ["a"] }, {
        a: { deliverables: [{ name: "a.pdf", format: "pdf" }] }, b: { deliverables: [{ name: "b.csv", format: "csv" }] }
    });
    value.expected_deliverables = [{ name: "x.pdf", format: "pdf" }, { name: "y.csv", format: "csv" }];
    same(changes.remove(value, "a").expected_deliverables, [{ name: "y.csv", format: "csv" }]);
});

test("a moved step waits for the stage before and is waited for by the stage after", () => {
    // Next to another step.
    same(waits(changes.move(chain(), "c", 1)), { a: [], b: ["a"], c: ["a"] });
    same(waits(changes.move(plan({ a: [], b: ["a"], c: ["b"], d: [] }), "d", 1)), { a: [], b: ["a"], c: ["b", "d"], d: ["a"] });
    // Into a stage of its own: first, in between, last.
    same(waits(changes.move(chain(), "b", 0, true)), { a: ["b"], b: [], c: ["a", "b"] });
    same(waits(changes.move(chain(), "a", 2, true)), { a: ["b"], b: [], c: ["a", "b"] });
    same(waits(changes.move(chain(), "a", 3, true)), { a: ["c"], b: [], c: ["b"] });
    // Where it already is.
    const value = chain();
    assert.equal(changes.move(value, "b", 1), value);
    same(waits(changes.move(chain(), "b", 1, true)), waits(chain()));
    same(waits(changes.move(chain(), "b", 2, true)), waits(chain()));
});

test("no move of any step in many random plans makes a circle or loses a step", () => {
    let seed = 7;
    const random = limit => (seed = seed * 48271 % 2147483647) % limit;
    for (let round = 0; round < 300; round += 1) {
        const size = 2 + random(7);
        const value = plan(Object.fromEntries([...Array(size).keys()].map(index => [
            `t${index}`, [...Array(index).keys()].filter(() => random(3) === 0).map(item => `t${item}`)])));
        const key = `t${random(size)}`;
        const layout = changes.stages(value);
        const own = random(2) === 0;
        const stage = random(layout.length + (own ? 1 : 0));
        const moved = changes.move(value, key, stage, own);
        assert.equal(changes.stages(moved).flat().length, size);
        for (const task of moved.tasks) assert.ok(!changes.followers(moved, task.key).has(task.key));
        // Steps that were not moved keep their order among each other.
        for (const task of value.tasks) {
            for (const later of changes.followers(value, task.key)) {
                if (task.key !== key && later !== key) assert.ok(changes.followers(moved, task.key).has(later));
            }
        }
        for (const other of (layout[own ? stage : stage + 1] || []).filter(item => item !== key)) {
            if (own || !layout[stage].includes(key)) assert.ok(changes.followers(moved, key).has(other));
        }
    }
});

test("a new employee keeps only the tools that they may hold", () => {
    const value = plan({ a: [], b: [] }, {
        a: { allowed_tools: ["web_search", "calculate", "read_attachment"] }, b: { computer: { hosts: ["x.test"] } }
    });
    const agent = { name: "Analyst", tools: ["calculate"], reads_attachments: true };
    const next = changes.assign(value, "a", agent).tasks[0];
    same([next.assigned_to, next.allowed_tools], ["Analyst", ["calculate", "read_attachment"]]);
    same(changes.assign(value, "a", { ...agent, reads_attachments: false }).tasks[0].allowed_tools, ["calculate"]);
    assert.throws(() => changes.assign(value, "b", agent), /only be done by Writer/);
});

test("new steps get a free key and fit into the tokens that are left", () => {
    let value = changes.add(changes.add(chain(), "Writer", 100000), "Writer", 900);
    same(value.tasks.slice(3).map(task => [task.key, task.estimated_tokens]), [["step-1", 4096], ["step-2", 900]]);
    value = changes.add(changes.remove(value, "step-1"), "Writer", -5);
    same(value.tasks.at(-1).key, "step-1");
    same(value.tasks.at(-1).estimated_tokens, 256);
    const added = (...place) => waits(changes.add(chain(), "Writer", 900, ...place));
    same(added(), { a: [], b: ["a"], c: ["b"], "step-1": ["c"] });
    same(added(0, false), { a: [], b: ["a", "step-1"], c: ["b"], "step-1": [] });
    same(added(0, true), { a: ["step-1"], b: ["a"], c: ["b"], "step-1": [] });
    same(added(1, true), { a: [], b: ["a", "step-1"], c: ["b"], "step-1": ["a"] });
});

test("the estimates of the plan follow its steps", () => {
    const original = { ...chain(), estimated_tokens: 5000, estimated_cost_micros: 100 };
    same(changes.totals(original, original), JSON.parse(JSON.stringify(original)));
    const more = changes.totals(changes.add(original, "Writer", 1000), original);
    same([more.estimated_tokens, more.estimated_seconds, more.estimated_cost_micros], [6000, 480, 120]);
    const low = { ...chain(), estimated_tokens: 10 };
    assert.equal(changes.totals(changes.add(low, "Writer", 1000), low).estimated_tokens, 4000);
});

test("problems are named before the server has to refuse the plan", () => {
    const text = (value, budget = 99999) => changes.problems(value, chain(), budget).map(item => item.text).join(" ");
    assert.equal(text(chain()), "");
    assert.match(text(changes.add(chain(), "Writer", 500)), /“New step” has no instructions yet/);
    assert.match(text(chain(), 2999), /3,000 tokens, but this workflow has only 2,999/);
    const file = (name, format = "pdf") => ({ deliverables: [{ name, format }] });
    assert.equal(text(plan({ a: [] }, { a: file("Über uns-1.pdf") })), "");
    for (const name of ["../a.pdf", ".pdf", "a.csv", "a.b.pdf"]) {
        assert.match(text(plan({ a: [] }, { a: file(name) })), /not a usable file name/, name);
    }
    assert.match(text(plan({ a: [], b: [] }, { a: file("x.pdf"), b: file("X.pdf") })), /same name/);
    assert.match(text(plan({ a: [] }, { a: { estimated_tokens: 0 } })), /between 1 and/);
    assert.match(text(plan({ a: [] }, { a: { completion_criteria: [] } })), /when it is done/);
});
