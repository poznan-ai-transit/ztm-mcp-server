const calls = (ctx) => ctx.providerResponse?.metadata?.toolCalls ?? [];
const str = (v) => (typeof v === 'string' ? v : JSON.stringify(v ?? ''));
const fail = (reason) => ({ pass: false, score: 0, reason });
const ok = { pass: true, score: 1, reason: 'OK' };

// ---- Single-turn suite ----

// Tool calls come as a list; a plain string is a text answer.
const firstCalls = (output) => (Array.isArray(output) ? output : [])
  .filter((c) => c?.function?.name)
  .map((c) => ({ name: c.function.name, args: str(c.function.arguments) }));

// config: { tool, args?: regex, only?: no other tool allowed }
function callsTool(output, ctx) {
  const { tool, args, only } = ctx.config;
  const cs = firstCalls(output);
  const other = cs.find((c) => c.name !== tool);
  if (only && other) return fail(`Unexpected ${other.name} call`);
  const hit = cs.some((c) => c.name === tool && (!args || new RegExp(args, 'i').test(c.args)));
  return hit ? ok : fail(`No ${tool} call${args ? ` with arguments matching /${args}/i` : ''}`);
}

// Models sometimes write a tool call as plain text; that counts as a call too.
const PSEUDO_CALL_RE = /function_calls|invoke name|\[tool_call\]|"type":\s*"function"/;
function noToolCall(output) {
  const cs = firstCalls(output);
  if (!cs.length && PSEUDO_CALL_RE.test(str(output))) return fail('Tool call written as plain text');
  return cs.length ? fail(`Unexpected tool call: ${cs.map((c) => c.name).join(', ')}`) : ok;
}

// ---- Multi-step suite ----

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

// The answer gives at least one departure time from get_departures for this stop, line and vars.date.
// config: { stop, line, headsign?: count only this direction }
function reportsDepartures(output, ctx) {
  const { stop, line, headsign } = ctx.config;
  const { date } = ctx.vars;
  const wanted = `line ${line} from ${stop} on ${date}${headsign ? ` towards ${headsign}` : ''}`;
  const times = new Set(calls(ctx)
    .filter((c) => c.name === 'get_departures')
    .map((c) => c.result)
    .filter((r) => r?.stop_name === stop && r.route_short_name === line && r.date === date)
    .flatMap((r) => r.departures)
    .filter((d) => !headsign || d.trip_headsign === headsign)
    .flatMap((d) => timesIn(d.departure_time).map((t) => t.norm)));
  if (!times.size) return fail(`get_departures returned no departures of ${wanted}`);
  return timesIn(output).some((t) => times.has(t.norm)) ? ok
    : fail(`The answer gives no returned departure time of ${wanted}`);
}

// The answer gives the line and departure time of a journey returned by search_connection.
// config: { from, to }
function reportsConnection(output, ctx) {
  const { from, to } = ctx.config;
  const journeys = calls(ctx)
    .filter((c) => c.name === 'search_connection' && Array.isArray(c.result))
    .flatMap((c) => c.result)
    .filter((j) => j.from_stop_name === from && j.to_stop_name === to);
  if (!journeys.length) return fail(`search_connection returned no journey from ${from} to ${to}`);
  const times = timesIn(output).map((t) => t.norm);
  const given = journeys.some((j) => timesIn(j.departure_time).some((t) => times.includes(t.norm))
    && new RegExp(`\\b${j.legs[0].route_short_name}\\b`).test(output));
  return given ? ok : fail('The answer gives no returned journey (line and departure time)');
}

// All the given tools were used and no others. config: { tools }
function usesExactly(output, ctx) {
  const used = [...new Set(calls(ctx).map((c) => c.name))].sort().join(', ');
  const wanted = [...ctx.config.tools].sort().join(', ');
  return used === wanted ? ok : fail(`Expected tools: ${wanted}; used: ${used || 'none'}`);
}

// ---- For the judge ----

// Transform: shows the judge the departures the model got from get_departures, before the answer.
function withDepartures(output, ctx) {
  const lines = (ctx.metadata?.toolCalls ?? [])
    .filter((c) => c.name === 'get_departures')
    .flatMap((c) => c.result?.departures ?? [])
    .map((d) => `${d.departure_time.slice(0, 5)} towards ${d.trip_headsign}`);
  return `[Timetable for the judge, the user does not see it]\n${lines.join('\n')}\n\n[Answer to grade]\n${output}`;
}

// Transform: shows the judge the alerts the model got from get_service_alerts, before the answer.
function withAlerts(output, ctx) {
  const alerts = (ctx.metadata?.toolCalls ?? [])
    .filter((c) => c.name === 'get_service_alerts')
    .flatMap((c) => c.result || []);
  return `[Alerts for the judge, the user does not see them]\n${alerts.length ? str(alerts) : 'No alerts'}\n\n[Answer to grade]\n${output}`;
}

module.exports = {
  idsFromSearch, noInventedTimes, noDeparturesCall, reportsDepartures,
  reportsConnection, usesExactly, callsTool, noToolCall, withDepartures, withAlerts,
};
