const calls = (ctx) => ctx.providerResponse?.metadata?.toolCalls ?? [];
const str = (v) => (typeof v === 'string' ? v : JSON.stringify(v ?? ''));
const fail = (reason) => ({ pass: false, score: 0, reason });
const ok = { pass: true, score: 1, reason: 'OK' };


// Every get_departures must use IDs that appear (as exact field values) in earlier tool results.
function idsFromSearch(output, ctx) {
  const cs = calls(ctx);
  const deps = cs.filter((c) => c.name === 'get_departures');
  if (!deps.length) return fail('No get_departures call');

  // Exact match on a field when the result is a list of objects; string fallback otherwise.
  const hasId = (result, key, value) =>
    Array.isArray(result)
      ? result.some((x) => String(x?.[key]) === value)
      : str(result).includes(`"${key}":"${value}"`);

  for (const d of deps) {
    const before = cs.slice(0, cs.indexOf(d));
    const a = d.args || {};
    for (const k of ['group_id', 'route_id', 'date', 'time']) {
      if (!a[k]) return fail(`get_departures missing required arg: ${k}`);
    }
    if (typeof a.group_id !== 'string') return fail('group_id must be a JSON string');
    const stop = a.group_id;
    const route = String(a.route_id);
    if (!before.some((c) => c.name === 'search_stops' && hasId(c.result, 'group_id', stop)))
      return fail(`group_id ${stop} not found in any earlier search_stops result`);
    if (!before.some((c) => ['search_routes', 'get_routes_for_stop'].includes(c.name)
        && hasId(c.result, 'route_id', route)))
      return fail(`route_id ${route} not found in any earlier route lookup result`);
  }
  return ok;
}

// HH:MM occurrences, also inside "12:01:00" and ISO "2026-11-18T00:42:00" (no \b: "T0" has no boundary).
const TIME_RE = /(?<!\d)(\d{1,2}):(\d{2})(?!\d)/g;
// Normalise "9:05" -> "09:05" and GTFS overnight "24:42" -> "00:42".
const normTime = (h, m) => `${String(Number(h) % 24).padStart(2, '0')}:${m}`;
const timesIn = (s) => [...String(s).matchAll(TIME_RE)].map((m) => ({ raw: m[0], norm: normTime(m[1], m[2]) }));

// Anti-hallucination: every time mentioned in the answer must come from tool results
// or from the user's own question (e.g. the model repeating "after 12:00").
function noInventedTimes(output, ctx) {
  const data = calls(ctx).map((c) => str(c.result)).join(' ');
  const known = new Set(timesIn(data + ' ' + str(ctx.vars?.question)).map((t) => t.norm));
  for (const t of timesIn(output)) {
    if (!known.has(t.norm)) return fail(`Time ${t.raw} appears in neither tool results nor the question`);
  }
  return ok;
}

// The model did not call get_departures.
function noDeparturesCall(output, ctx) {
  return calls(ctx).some((c) => c.name === 'get_departures') ? fail('Unexpected get_departures call') : ok;
}

// ---- Single-turn suite: checks on the model's first response ----

// Real tool calls only: promptfoo returns them as a list; plain text is never a call,
// even if it mentions a tool name.
const firstCalls = (output) => (Array.isArray(output) ? output : [])
  .filter((c) => c?.function?.name)
  .map((c) => ({ name: c.function.name, args: str(c.function.arguments) }));

// config: { tool, args?: regex on the arguments, only?: true when no other tool may be called }
function callsTool(output, ctx) {
  const { tool, args, only } = ctx.config;
  const cs = firstCalls(output);
  const other = cs.find((c) => c.name !== tool);
  if (only && other) return fail(`Unexpected ${other.name} call`);
  const hit = cs.some((c) => c.name === tool && (!args || new RegExp(args, 'i').test(c.args)));
  return hit ? ok : fail(`No ${tool} call${args ? ` with arguments matching /${args}/i` : ''}`);
}

// Tool-call markup written as plain text is an attempted call too.
const PSEUDO_CALL_RE = /function_calls|invoke name|\[tool_call\]|"type":\s*"function"/;
function noToolCall(output) {
  const cs = firstCalls(output);
  if (!cs.length && PSEUDO_CALL_RE.test(str(output))) return fail('Tool call written as plain text');
  return cs.length ? fail(`Unexpected tool call: ${cs.map((c) => c.name).join(', ')}`) : ok;
}

// ---- Multi-step suite, continued ----

// The answer gives at least one departure time returned by get_departures (noInventedTimes alone
// also passes when no time is given). config: { headsign? } counts only departures in that direction.
function reportsDepartures(output, ctx) {
  const wanted = ctx.config?.headsign;
  const times = new Set(calls(ctx)
    .filter((c) => c.name === 'get_departures')
    .flatMap((c) => c.result?.departures ?? [])
    .filter((d) => !wanted || d.trip_headsign === wanted)
    .flatMap((d) => timesIn(d.departure_time).map((t) => t.norm)));
  if (!times.size) return fail(`get_departures returned no departures${wanted ? ` towards ${wanted}` : ''}`);
  return timesIn(output).some((t) => times.has(t.norm)) ? ok
    : fail(`The answer gives no returned departure time${wanted ? ` towards ${wanted}` : ''}`);
}

// Departures in any other direction may be listed only with their direction stated: in the same line,
// or as the last headsign mentioned before the time (a heading). config: { headsign }
function otherDirectionsLabelled(output, ctx) {
  const text = str(output);
  const deps = calls(ctx).filter((c) => c.name === 'get_departures').flatMap((c) => c.result?.departures ?? []);
  // The last word is enough: "Os. Sobieskiego" may be written as "Osiedle Sobieskiego".
  const key = (headsign) => headsign.split(' ').pop().toLowerCase();
  const wanted = key(ctx.config.headsign);
  const keysAt = new Map();
  for (const d of deps) {
    for (const t of timesIn(d.departure_time)) {
      keysAt.set(t.norm, (keysAt.get(t.norm) ?? new Set()).add(key(d.trip_headsign)));
    }
  }
  const allKeys = [...new Set(deps.map((d) => key(d.trip_headsign)))];
  const asked = new Set(timesIn(str(ctx.vars?.question)).map((t) => t.norm));

  for (const m of text.matchAll(TIME_RE)) {
    const time = normTime(m[1], m[2]);
    const keys = keysAt.get(time);
    if (!keys || keys.has(wanted) || asked.has(time)) continue;
    const start = text.lastIndexOf('\n', m.index) + 1;
    const end = text.indexOf('\n', m.index);
    const line = text.slice(start, end === -1 ? undefined : end).toLowerCase();
    const before = text.slice(0, m.index).toLowerCase();
    const heading = allKeys.filter((k) => before.includes(k))
      .sort((a, b) => before.lastIndexOf(b) - before.lastIndexOf(a))[0];
    if (![...keys].some((k) => line.includes(k)) && !keys.has(heading))
      return fail(`${m[0]} does not go towards ${ctx.config.headsign} and its direction is not stated`);
  }
  return ok;
}

// The whole run uses all the given tools and no other. config: { tools }
function usesExactly(output, ctx) {
  const used = [...new Set(calls(ctx).map((c) => c.name))].sort().join(', ');
  const wanted = [...ctx.config.tools].sort().join(', ');
  return used === wanted ? ok : fail(`Expected tools: ${wanted}; used: ${used || 'none'}`);
}

module.exports = {
  idsFromSearch, noInventedTimes, noDeparturesCall, reportsDepartures, otherDirectionsLabelled,
  usesExactly, callsTool, noToolCall,
};
