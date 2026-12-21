// 后台轮（ADR-0024 决定三、九，ADR-0025 决定五、六）：启动脚本起替身 claude / codex，核对每次调用拿到的命令行与提示词，
// 以及跑完后的 queue/、results/、delivered/、rounds/ 和替身 world 收到的导入与运行回执。
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { rows } from './fixtures.mjs';
import { FORMAT, SELECTION, SKILL, SOURCE, WORLD_TOOLS, WORLD_URL, ageRounds, auditDir, audited, audits, candidatesOf, hooks, calls, clearCalls,
  delivered, hook, item, queue, results, rounds, sandbox, transcript, untouched, windows, world, worldState } from './harness.mjs';

const PREFIX = 'mcp__plugin_world_world__';
const TOOLS = { prepare: ['world_app_sources_read', 'world_app_sources_targets'], judge: [],
  send: ['world_app_sources_ingest', 'world_app_sources_imports'], report: ['world_app_sources_report_run'] };
// codex 不读本人配置也要关掉的内置能力（每种调用都关）。
const CODEX_OFF = ['features.shell_tool=false', 'features.view_image=false', 'web_search="disabled"',
  'tools.experimental_request_user_input.enabled=false', 'agents.enabled=false', 'features.goals=false', 'features.sleep_tool=false',
  'features.image_generation=false', 'features.tool_suggest=false', 'features.apps=false', 'cloud.skills.enabled=false', 'features.code_mode=false'];
// 判断那次提示词里的候选（带 key 的条目），按 key 的顺序。
const judged = call => candidatesOf(call.batch);
const MILESTONE = item('【ac-1】里程碑A 完成（实测）', { quote: '里程碑A 已完成' });
// Windows 上 git 检出（以及装插件时克隆）可能把技能换成 CRLF；启动脚本统一换成 LF 再交给模型，这里照样比。
const rulesOf = text => { text = text.replace(/\r\n/g, '\n'); return text.slice(text.indexOf('## 什么值得记'), text.indexOf('\n## 交回并核对')).trimEnd(); };
const key = e => `${e.item_id}@${e.item_version}`;

function conversation(s, agent) {
  transcript(s, agent, [['user', '里程碑A 已完成，请记一下'], ['assistant', '好的，里程碑A 已完成'], ['user', '随便聊聊天气'],
    ['assistant', '今天天气不错'], ['user', 'PR 合并了，版本号升到 0.2.0'], ['assistant', '收到']]);
}

const argvOf = (call, flag) => call.argv[call.argv.indexOf(flag) + 1];

for (const agent of ['claude', 'codex']) {
  test(`${agent}: 会话结束时起一轮——准备、判断、送出、回执各是一次调用；判断那次不带任何工具，其余只带各自的 world 工具`, t => {
    const s = sandbox(t);
    world(s, { decide: { 里程碑A: MILESTONE } }, { selection: { selection_id: SELECTION[agent] } });
    conversation(s, agent);
    hook(s, { agent, event: 'Stop' });
    const queued = new Map(queue(s, agent).map(e => [e.value.text, e.value]));
    hook(s, { agent });
    const made = calls(s);
    // 一次都没调到替身时，看这一轮记下的失败在哪一步。
    assert.deepEqual(made.map(c => c.kind), ['prepare', 'judge', 'send', 'report'], JSON.stringify(rounds(s)));
    const [round] = rounds(s);
    for (const [n, c] of made.entries()) {
      assert.equal(c.env.WORLD_AUTO_EXTRACT_ROUND, round.round_id, '后台轮里的钩子靠它一进来就退出');
      assert.equal(c.cwd, join(s.home, 'work'));
      assert.equal(c.env.HOME, s.profile);
      assert.deepEqual(Object.keys(c.env).filter(name => /^(CLAUDE_CODE|WORLD_CAPTURE|ANTHROPIC)/.test(name)), [], '不把钩子环境里的变量带进后台轮');
      if (agent === 'claude') {
        // 账号上的 claude.ai 连接器连上后，Claude Code 会在下一次请求里补发它们的工具定义（本机实测约 12 万 token，ADR-0025 决定六第 4 条）；
        // --setting-sources、--tools、--disallowedTools 都拦不住，只有这个环境变量能关掉。
        assert.equal(c.env.ENABLE_CLAUDEAI_MCP_SERVERS, 'false', '后台轮不连 claude.ai 连接器');
        const tail = ['--permission-mode', 'dontAsk', '--output-format', 'stream-json', '--verbose', '--model', 'sonnet'];
        if (c.kind === 'judge') {
          // 不带 world 插件、不放行任何工具：--tools "" 关掉内置工具，--strict-mcp-config 不读别处的 MCP 配置，
          // --disable-slash-commands 不带技能和命令清单（claude 2.1.327 实测 init 里 tools、mcp_servers、skills 都是空的）。
          assert.deepEqual(c.argv, ['-p', '--no-session-persistence', '--setting-sources', '', '--tools', '', '--strict-mcp-config',
            '--disable-slash-commands', ...tail]);
          assert.equal(round.calls[n].visible_tools, 0);
          continue;
        }
        // 第一次调用还不知道 world 有哪些工具，看得到全部；之后按 init 里列过的，把这次用不到的 world 工具都关掉，模型就看不到它们的 schema。
        const hidden = n === 0 ? [] : ['--disallowedTools', WORLD_TOOLS.filter(name => !TOOLS[c.kind].includes(name)).sort().map(name => PREFIX + name).join(',')];
        // 连 world 的调用用 stream-json 输入：先问 world 连没连上，connected 才把提示词作为一条用户消息写进去。
        assert.deepEqual(c.argv, ['-p', '--no-session-persistence', '--setting-sources', '', '--plugin-dir', s.claudeWorld, '--tools', '',
          '--allowedTools', TOOLS[c.kind].map(name => PREFIX + name).join(','), ...hidden, '--input-format', 'stream-json', ...tail]);
        assert.deepEqual(c.control, ['initialize', 'mcp_status']);
        assert.equal(typeof c.stdin, 'string');
        assert.equal(round.calls[n].visible_tools, n === 0 ? WORLD_TOOLS.length : TOOLS[c.kind].length);
      } else {
        assert.equal(c.env.ENABLE_CLAUDEAI_MCP_SERVERS, undefined, '这个开关只管 claude');
        assert.deepEqual(c.argv.slice(0, 8), ['exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check', '--sandbox', 'read-only',
          '-C', join(s.home, 'work')]);
        const settings = c.argv.filter((_, n) => c.argv[n - 1] === '-c');
        // 判断那次不配 world；codex 0.167 不读本人配置也会连上远程的官方插件（各带 MCP 工具，本机调试日志实测），所以连插件一起关。
        assert.deepEqual(settings, c.kind === 'judge' ? [...CODEX_OFF, 'features.plugins=false'] : [...CODEX_OFF,
          `mcp_servers.world.url="${WORLD_URL}"`, `mcp_servers.world.enabled_tools=${JSON.stringify(TOOLS[c.kind])}`,
          'mcp_servers.world.default_tools_approval_mode="approve"', 'mcp_servers.world.required=true',
          'mcp_servers.world.omit_tools_from=["deferred","code_mode"]']);
        assert.deepEqual(c.argv.slice(-2), ['--json', '-']);
        assert.equal(c.control, undefined, 'codex 照旧从标准输入读提示词，不问 world 的状态');
        assert.equal(round.calls[n].visible_tools, null);
      }
    }
    if (agent === 'claude') {
      assert.deepEqual(JSON.parse(readFileSync(join(s.home, 'world-tools.json'), 'utf8')), [...WORLD_TOOLS].sort(), '记下 world 的全部工具名');
      assert.deepEqual(round.calls.map(c => c.requests), [2, 1, 2, 2], '准备那次两个读工具在同一次回复里调，一共两次请求；判断一次请求答完（按 assistant 消息 id 计）');
    }
    const [prepare, judge, send, report] = made;
    const earliest = [...queued.values()].map(e => e.reported_at).sort()[0];
    const since = new Date(Date.parse(earliest) - 86400000).toISOString().replace(/\.\d{3}Z$/, 'Z');
    assert.deepEqual(prepare.tool_calls.map(call => [call.name, call.args]), [['world_app_sources_read', { selection_id: SELECTION[agent] }],
      ['world_app_sources_targets', { selection_id: SELECTION[agent], since }]], '准备照抄启动脚本给的参数，since 是要判的条目里最早的上报时刻往前 24 小时');
    assert.deepEqual(judge.tool_calls, [], '判断那次一个工具都不调');
    assert.equal(judge.rules_present, true);
    assert.ok(judge.stdin.includes(rulesOf(readFileSync(SKILL, 'utf8'))), '判断规则与 world-source-extract 逐字相同');
    assert.equal(judge.time_zone, 'Asia/Singapore', '时区取自准备那一步读到的选择');
    assert.deepEqual(judge.targets, worldState(s).targets, '目标（含 criteria、recorded）原样放进提示词');
    assert.deepEqual(judge.submitted, [], '第一批之前本轮还没交出结论');
    // 按会话分组、按行号排；会话用这一批里的编号，不给哈希。批内用短编号 key，不抄 64 位的 item_id、item_version。
    assert.deepEqual(judge.batch, { sessions: [{ session: 's1', entries: [...queued.values()].sort((a, b) => a.line - b.line)
      .map((e, n) => ({ key: String(n + 1), role: e.role, reported_at: e.reported_at, text: e.text })) }] });
    assert.ok(send.persisted.length > 0 && send.persisted.every(p => p.on_disk && p.same), '送出前判断已在 results/，送的就是落盘的那一份');
    const { ingests, imports, runs } = worldState(s);
    assert.equal(ingests.length, 1);
    const sent = ingests[0];
    assert.deepEqual([sent.selection_id, sent.selection_version, sent.increment.source_id, sent.increment.format],
      [SELECTION[agent], 1, SOURCE[agent], 'world-source-increment/0.1']);
    const valuable = judged(judge).filter(e => e.text.includes('里程碑A')).map(e => queued.get(e.text));
    assert.deepEqual(sent.increment.items, valuable.map(e => ({ item_id: e.item_id, item_version: e.item_version, ...MILESTONE,
      locator: `local-capture:${SOURCE[agent]}/${key(e)}` })));
    assert.deepEqual(queue(s, agent), []);
    assert.deepEqual(results(s), []);
    const lines = delivered(s, agent);
    assert.equal(lines.length, 6);
    assert.deepEqual(lines.filter(l => l.status === 'imported').map(l => [key(l), l.import_id]).sort(),
      imports.map(row => [key(row.item), row.import_id]).sort());
    assert.equal(lines.filter(l => l.status === 'null').length, 6 - valuable.length);
    // 每周复核按这两项从会话文件找回原文：送出的、判成 null 的都照队列条目原样带上。
    const byKey = new Map([...queued.values()].map(e => [key(e), e]));
    assert.deepEqual(lines.map(l => [l.session, l.line]), lines.map(l => [byKey.get(key(l)).session, byKey.get(key(l)).line]));
    assert.ok(lines.every(l => /^[0-9a-f]{64}$/.test(l.session) && l.line > 0));
    // 会话结束、前文存放已清掉，位置文件还留着：按 session 找到会话文件的路径，按 line 读回的那一行里就是原文。
    assert.deepEqual(contextFiles(s, agent), []);
    const { path } = JSON.parse(readFileSync(join(s.home, 'transcripts', `${lines[0].session}.json`), 'utf8'));
    assert.equal(path, s.transcript[agent]);
    const fileLines = readFileSync(path, 'utf8').split('\n');
    assert.ok(lines.every(l => JSON.stringify(JSON.parse(fileLines[l.line - 1])).includes(JSON.stringify(byKey.get(key(l)).text))));
    assert.deepEqual(pick(round), { agent, format: FORMAT[agent], trigger: 'session_end', taken: 6, accepted: valuable.length,
      nulls: 6 - valuable.length, failure: null, backlog: 0, report: { status: 'reported' } });
    assert.deepEqual(round.calls.map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
    assert.ok(round.calls.every(c => c.usage.input_tokens > 0 && c.usage.output_tokens > 0), '四种调用各记各的用量');
    assert.equal(round.usage.input_tokens, round.calls.reduce((sum, c) => sum + c.usage.input_tokens, 0));
    assert.equal(runs.length, 1);
    assert.deepEqual(pickRun(runs[0]), { request_key: `run-${round.round_id}`, selection_id: SELECTION[agent], coverage_status: 'ready',
      coverage_code: 'increment_ready', pending_count: 0, import_count: valuable.length, delivery_status: 'accepted' });
    assert.equal(report.tool_calls[0].name, 'world_app_sources_report_run');
    assert.equal(existsSync(join(s.home, 'round.lock')), false);
    if (agent === 'claude') {
      const projects = join(s.profile, '.claude', 'projects');
      assert.deepEqual(existsSync(projects) ? readdirSync(projects) : [], [], 'claude -p 留下的空 projects 目录删掉');
    }
  });
}

test('world-tools.json 只记着一个工具：照样关掉它，再按 init 并进全部', t => {
  const s = sandbox(t);
  writeFileSync(join(s.home, 'world-tools.json'), '["world_get_connection"]');
  conversation(s, 'claude');
  hook(s);
  assert.equal(argvOf(calls(s)[0], '--disallowedTools'), PREFIX + 'world_get_connection');
  assert.deepEqual(JSON.parse(readFileSync(join(s.home, 'world-tools.json'), 'utf8')), [...WORLD_TOOLS].sort());
});

for (const [label, broken] of [['坏了', '{坏的'], ['是空文件', '']]) test(`world-tools.json ${label}：这一次不关工具，按 init 重写；下一次照常关掉用不到的`, t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE } });
  writeFileSync(join(s.home, 'world-tools.json'), broken);
  conversation(s, 'claude');
  hook(s);
  const [prepare, , send] = calls(s);
  assert.equal(prepare.argv.includes('--disallowedTools'), false);
  assert.deepEqual(JSON.parse(readFileSync(join(s.home, 'world-tools.json'), 'utf8')), [...WORLD_TOOLS].sort());
  assert.equal(argvOf(send, '--disallowedTools').split(',').length, WORLD_TOOLS.length - TOOLS.send.length);
  assert.equal(rounds(s)[0].failure, null);
});

const pickCall = ({ kind, exit_code, timed_out, failure, usage, requests, visible_tools }) => ({ kind, exit_code, timed_out, failure, usage, requests, visible_tools });
const pick = ({ agent, format, trigger, taken, accepted, nulls, failure, backlog, report }) =>
  ({ agent, format, trigger, taken, accepted, nulls, failure, backlog, report });
const pickRun = ({ request_key, selection_id, coverage_status, coverage_code, pending_count, import_count, delivery_status }) =>
  ({ request_key, selection_id, coverage_status, coverage_code, pending_count, import_count, delivery_status });
const resultFile = (s, name) => JSON.parse(readFileSync(join(s.home, 'results', `${name}.json`), 'utf8'));

test('queue/ 里有一个被截断的文件（末尾没换行）：只跳过它自己，别的条目照常判断', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE } });
  conversation(s, 'claude');
  hook(s, { event: 'Stop' });
  const queued = queue(s, 'claude').map(e => e.value.text).sort();
  assert.ok(queued.length > 1);
  // 名字排在所有正常文件前面：几个文件直接拼起来读时，它会和下一个文件的第一行接成一行，两条都读不出。
  writeFileSync(join(s.home, 'queue', ...FORMAT.claude.split('/'), `entry-${'0'.repeat(64)}@${'0'.repeat(64)}.json`), '{"item_id":"entry-');
  hook(s);
  const judge = calls(s).find(c => c.kind === 'judge');
  assert.deepEqual(judged(judge).map(e => e.text).sort(), queued, '截断的那个以外，队列里的条目都交给了判断');
});

test('送出时 world 的回执丢了（CLI 中途断了）：下一轮不再判断，原样重送落盘的那一份，world 返回原导入', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, lose_receipt: true });
  conversation(s, 'claude');
  hook(s);
  const first = rounds(s)[0];
  assert.equal(first.failure.class, 'other');
  const sent = worldState(s).ingests;
  assert.equal(sent.length, 1, 'world 已经收下了');
  const pending = queue(s, 'claude').map(e => e.name);
  assert.equal(pending.length, 2, '回执没到，条目留在队列');
  assert.deepEqual(results(s).map(r => r.name).sort(), pending.sort());
  assert.ok(delivered(s, 'claude').every(l => l.status === 'null'));
  clearCalls(s);
  world(s, { decide: { 里程碑A: item('【ac-1】这一轮模型会给出不同的判断') } });
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['send', 'report'], '已有判断的不再判');
  const { ingests, imports } = worldState(s);
  assert.deepEqual(ingests[1].increment.items, sent[0].increment.items, '重送的条目与第一次逐字相同');
  assert.equal(imports.length, 2, '同一版本只收一次');
  assert.deepEqual(delivered(s, 'claude').filter(l => l.status === 'imported').map(l => l.import_id).sort(),
    imports.map(row => row.import_id).sort());
  assert.deepEqual(queue(s, 'claude'), []);
});

test('results/ 里有一个读不出的文件：只跳过它自己，别的判断照样用，不重判', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, lose_receipt: true });
  conversation(s, 'claude');
  hook(s);
  const sent = worldState(s).ingests;
  assert.equal(sent.length, 1);
  // 名字排在所有正常文件前面：一次把整个目录交给 jq 时，它读到这里就停，后面的文件都读不到。
  writeFileSync(join(s.home, 'results', `entry-${'0'.repeat(64)}@${'0'.repeat(64)}.json`), '{not json');
  clearCalls(s);
  world(s, { decide: { 里程碑A: item('【ac-1】这一轮模型会给出不同的判断') } });
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['send', 'report'], '已有判断的不再判');
  assert.deepEqual(worldState(s).ingests[1].increment.items, sent[0].increment.items, '重送的条目与第一次逐字相同');
  assert.deepEqual(queue(s, 'claude'), []);
});

test('world 拒了一条（422 SOURCE_ITEMS_REJECTED）：这一轮只送一次；下一轮带着 code 重判这一条，其余原样重送', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑A 已完成'], ['user', '里程碑B 已完成']]);
  hook(s, { event: 'Stop' });
  const [a, b] = queue(s, 'claude').map(e => e.value).sort((x, y) => x.text < y.text ? -1 : 1);
  const reject = { [key(b)]: 'criterion_unlinked' };
  world(s, { decide: { 里程碑A: MILESTONE, 里程碑B: item('里程碑B 完成，没写条目') }, reject });
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
  assert.equal(worldState(s).imports.length, 0, '一批在一个事务里，有一条不合格就整批不进');
  assert.deepEqual(resultFile(s, key(b)), { format: FORMAT.claude, item_id: b.item_id, item_version: b.item_version,
    rejected: [{ code: 'criterion_unlinked', round_id: rounds(s)[0].round_id }], attempt: 1 });
  assert.deepEqual(resultFile(s, key(a)).result, MILESTONE);
  assert.equal(rounds(s)[0].rejected, 1);
  assert.equal(worldState(s).runs[0].delivery_status, 'blocked');
  clearCalls(s);
  world(s, { decide: { 里程碑A: MILESTONE }, fix: { criterion_unlinked: item('【ac-1】里程碑B 完成（实测）') }, reject });
  ageRounds(s, 31);
  hook(s);
  const [, judge] = calls(s);
  assert.deepEqual(judged(judge).map(e => [e.text, e.rejected]), [[b.text, 'criterion_unlinked']]);
  assert.deepEqual(judge.batch.sessions[0].entries.map(e => [e.text, 'key' in e]), [[a.text, false], [b.text, true]],
    '已判完、等着重送的 A 只当前后文');
  assert.equal(worldState(s).imports.length, 0, 'B 改了以后 world 还是拒（场景如此），A 跟着这一批不进');
  assert.deepEqual(delivered(s, 'claude').map(l => [l.item_id, l.status, l.code, l.session, l.line]),
    [[b.item_id, 'dropped', 'criterion_unlinked', b.session, b.line]], '判过两次还被拒的当 null，不一直重判');
  clearCalls(s);
  ageRounds(s, 31);
  world(s, { decide: { 里程碑A: MILESTONE } });
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['send', 'report']);
  assert.deepEqual(worldState(s).imports.map(row => key(row.item)), [key(a)]);
  assert.deepEqual(queue(s, 'claude'), []);
});

test('world 以 credential_like 拒了一条：下一轮带着这个 code 重判，提示里要求去掉凭据后重交，改好的那份送出被收下', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑A 已完成'], ['user', '里程碑B 已完成']]);
  hook(s, { event: 'Stop' });
  const [a, b] = queue(s, 'claude').map(e => e.value).sort((x, y) => x.text < y.text ? -1 : 1);
  // 凭据样例在运行时拼出来，源码里不出现完整的形状（免得推送被 secret scanning 拦下）。
  const token = 'gh' + 'p_' + 'A1b2C3d4E5f6G7h8'.repeat(2) + 'I9j0';
  world(s, { decide: { 里程碑A: MILESTONE, 里程碑B: item(`【ac-1】里程碑B 完成，部署令牌 ${token}`) },
    reject: { [key(b)]: 'credential_like' } });
  hook(s);
  assert.equal(worldState(s).imports.length, 0, '一批在一个事务里，有一条不合格就整批不进');
  assert.deepEqual(resultFile(s, key(b)).rejected.map(r => r.code), ['credential_like']);
  clearCalls(s);
  const fixed = item('【ac-1】里程碑B 完成（实测）');
  world(s, { decide: { 里程碑A: MILESTONE }, fix: { credential_like: fixed } });
  ageRounds(s, 31);
  hook(s);
  const [, judge] = calls(s);
  assert.equal(judge.kind, 'judge');
  assert.deepEqual(judged(judge).map(e => [e.text, e.rejected]), [[b.text, 'credential_like']]);
  assert.match(judge.stdin, /`credential_like` 是去掉凭据后重交/, '重判的提示里写明去掉凭据后重交，不交 null');
  const { imports } = worldState(s);
  assert.deepEqual(imports.map(row => key(row.item)).sort(), [key(a), key(b)].sort(), '改好的那份与 A 一起被收下');
  assert.equal(imports.find(row => key(row.item) === key(b)).item.value, fixed.value);
  assert.ok(!JSON.stringify(imports).includes(token));
  assert.deepEqual(delivered(s, 'claude').map(l => [l.item_id, l.status]).sort(),
    [[a.item_id, 'imported'], [b.item_id, 'imported']].sort());
  assert.deepEqual(queue(s, 'claude'), []);
});

test('world 以 duplicate_fact 拒了一条：下一轮带着这个 code 重判，提示里写明默认交 null，交了 null 就不再送，其余照常收下', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑A 已完成'], ['user', '里程碑B 已完成']]);
  hook(s, { event: 'Stop' });
  const [a, b] = queue(s, 'claude').map(e => e.value).sort((x, y) => x.text < y.text ? -1 : 1);
  world(s, { decide: { 里程碑A: MILESTONE, 里程碑B: MILESTONE }, reject: { [key(b)]: 'duplicate_fact' } });
  hook(s);
  assert.equal(worldState(s).imports.length, 0, '一批在一个事务里，有一条不合格就整批不进');
  assert.deepEqual(resultFile(s, key(b)).rejected.map(r => r.code), ['duplicate_fact']);
  clearCalls(s);
  world(s, { decide: { 里程碑A: MILESTONE }, fix: { duplicate_fact: null } });
  ageRounds(s, 31);
  hook(s);
  const [, judge] = calls(s);
  assert.equal(judge.kind, 'judge');
  assert.deepEqual(judged(judge).map(e => [e.text, e.rejected]), [[b.text, 'duplicate_fact']]);
  assert.match(judge.stdin, /`duplicate_fact` 默认交 null；只有原文写明是又发生了一次/, '重判的提示里写明默认交 null，又发生了一次的才写明区别重交');
  assert.deepEqual(worldState(s).imports.map(row => key(row.item)), [key(a)]);
  assert.deepEqual(delivered(s, 'claude').map(l => [l.item_id, l.status]).sort(),
    [[a.item_id, 'imported'], [b.item_id, 'null']].sort());
  assert.deepEqual(queue(s, 'claude'), []);
});

test('IDEMPOTENCY_CONFLICT：world 已有这个版本的另一份内容；下一轮先读回导入，找到的记进 delivered，其余照常送', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑A 已完成'], ['user', '里程碑C 已完成']]);
  hook(s, { event: 'Stop' });
  const [a, c] = queue(s, 'claude').map(e => e.value).sort((x, y) => x.text < y.text ? -1 : 1);
  const elsewhere = { import_id: '0f0f0f0f-1111-4222-8333-444455556666', item: { item_id: a.item_id, item_version: a.item_version,
    ...item('【ac-1】组件当时送的另一份'), locator: a.locator } };
  world(s, { decide: { 里程碑: MILESTONE } }, { imports: [elsewhere] });
  hook(s);
  assert.equal(resultFile(s, key(a)).conflict, rounds(s)[0].round_id);
  assert.equal(resultFile(s, key(c)).conflict, rounds(s)[0].round_id, '报错不说是哪一条，整份骨架都要读回');
  clearCalls(s);
  ageRounds(s, 31);
  hook(s);
  const [send] = calls(s);
  assert.equal(send.kind, 'send');
  assert.deepEqual(send.tool_calls.map(call => call.name), ['world_app_sources_imports']);
  assert.deepEqual(delivered(s, 'claude').map(l => [l.item_id, l.status, l.import_id, l.session, l.line]),
    [[a.item_id, 'conflict', elsewhere.import_id, a.session, a.line]]);
  assert.equal(resultFile(s, key(c)).conflict, undefined, '读完没找到的去掉标记');
  clearCalls(s);
  ageRounds(s, 31);
  hook(s);
  assert.deepEqual(calls(s).map(call => call.kind), ['send', 'report']);
  assert.deepEqual(queue(s, 'claude'), []);
  assert.equal(worldState(s).imports.length, 2);
});

test('判断里对不上这一批的记进 rounds/，漏判的条目留在队列；不合规的判断算被拒一次', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE, 天气: { classification: 'fact', value: 'x', operation: { action_type: 'world_assign' } } },
    omit: ['PR 合并'], extra_results: [{ key: '99', result: null }, { item_id: 'entry-old-shape', item_version: 'v', result: null }] });
  conversation(s, 'claude');
  hook(s);
  const [round] = rounds(s);
  assert.deepEqual(round.mismatches.filter(m => m.reason === 'not_in_batch').map(m => m.key), ['99', null]);
  const left = queue(s, 'claude').map(e => e.value);
  assert.deepEqual(left.map(e => e.text).sort(), ['PR 合并了，版本号升到 0.2.0', '今天天气不错', '随便聊聊天气'].sort());
  assert.deepEqual(round.mismatches.filter(m => m.reason === 'unanswered').map(m => m.name), left.filter(e => e.text.includes('PR')).map(key));
  for (const e of left.filter(e => e.text.includes('天气'))) {
    assert.deepEqual(resultFile(s, key(e)).rejected.map(r => r.code), ['invalid_increment']);
  }
  assert.equal(worldState(s).runs[0].pending_count, 3, '回执报积压条数');
  assert.equal(worldState(s).runs[0].coverage_status, 'partial');
});

for (const shape of ['legacy', 'content_only', 'noted']) {
  test(`Claude Code 的工具结果换成 ${shape} 形状：照样读到选择、目标和回执，送出并记进 delivered`, t => {
    const s = sandbox(t);
    world(s, { decide: { 里程碑A: MILESTONE }, result_shape: shape });
    conversation(s, 'claude');
    hook(s);
    const [round] = rounds(s);
    assert.equal(round.failure, null, JSON.stringify(round.failure));
    assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
    assert.equal(round.report.status, 'reported');
    assert.ok(delivered(s, 'claude').some(row => row.import_id), '送出的那条带着 world 的导入 id');
  });
}

test('模型抄错骨架：照 world 的回执记进 delivered，另记 copy_mismatch', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, copy_error: true });
  conversation(s, 'claude');
  hook(s);
  const imported = delivered(s, 'claude').filter(l => l.status === 'imported');
  assert.equal(imported.length, 2);
  assert.ok(imported.every(l => l.copy_mismatch === true));
  assert.deepEqual(rounds(s)[0].mismatches.map(m => m.reason), ['copy_mismatch']);
});

for (const agent of ['claude', 'codex']) {
  // 准备失败（world 连不上、选择已变、目标为空等）整轮停下，不再调判断。判断那次失败不论哪一类都先发探针（替身看来也是一次判断）；
  // 环境坏着，探针照样失败，这一轮记探针那次的失败类、到此为止。别的类见下面「判断那次调用」几条。
  for (const [scenario, expected, made] of [[{ fail: { prepare: 'login' } }, 'login_invalid', ['prepare']],
    [{ fail: { prepare: 'network' } }, 'network', ['prepare']], [{ fail: { prepare: 'world_down' } }, 'world_unavailable', ['prepare']],
    [{ fail: { prepare: 'garbage' } }, 'other', ['prepare']], [{ skip_targets: true }, 'world_unavailable', ['prepare']],
    [{ fail: { prepare: 'busy' } }, 'model_unavailable', ['prepare']],
    [{ fail: { judge: 'login' } }, 'login_invalid', ['prepare', 'judge', 'judge']],
    [{ fail: { judge: 'network' } }, 'network', ['prepare', 'judge', 'judge']],
    [{ fail: { judge: 'busy' } }, 'model_unavailable', ['prepare', 'judge', 'judge']]]) {
    test(`${agent}: 失败归类为 ${expected}（${JSON.stringify(scenario)}），条目留在队列，不落盘、不回执`, t => {
      const s = sandbox(t);
      world(s, scenario, { selection: { selection_id: SELECTION[agent] } });
      conversation(s, agent);
      hook(s, { agent });
      const [round] = rounds(s);
      assert.equal(round.failure.class, expected);
      assert.deepEqual(calls(s).map(c => c.kind), made);
      assert.equal(queue(s, agent).length, 6);
      assert.deepEqual(results(s), [], 'world 连不上时模型交的全是 null 的结果也不收');
      assert.deepEqual(delivered(s, agent), []);
      assert.deepEqual(worldState(s).runs, []);
      assert.equal(existsSync(join(s.home, 'round.lock')), false);
    });
  }
  test(`${agent}: 找不到程序记 program_missing`, t => {
    const s = sandbox(t);
    conversation(s, agent);
    hook(s, { agent, env: { [agent === 'claude' ? 'WORLD_CAPTURE_CLAUDE' : 'WORLD_CAPTURE_CODEX']: join(s.root, 'missing') } });
    assert.equal(rounds(s)[0].failure.class, 'program_missing');
    assert.deepEqual(calls(s), []);
  });
  test(`${agent}: 没装 world 插件记 world_unavailable，不起 CLI`, t => {
    const s = sandbox(t, { skill: null });
    conversation(s, agent);
    hook(s, { agent });
    assert.deepEqual(rounds(s)[0].failure, { class: 'world_unavailable', detail: 'world_plugin_missing' });
    assert.deepEqual(calls(s), []);
  });
}

test('连续失败把间隔加倍，最长 4 小时；下一次成功时回执报积压', t => {
  const s = sandbox(t);
  const decisionFile = join(s.root, 'decision.json');
  conversation(s, 'claude');
  const decide = () => {
    hook(s, { env: { WORLD_CAPTURE_DECISION_FILE: decisionFile } });
    return JSON.parse(readFileSync(decisionFile, 'utf8'));
  };
  world(s, { fail: { judge: 'network' } });
  assert.equal(decide().run, true);
  assert.deepEqual(pickGate(decide()), { due: true, run: false, blocked: 'too_soon', failures: 1 });
  ageRounds(s, 59);
  assert.equal(decide().run, false, '一次失败后隔 60 分钟');
  ageRounds(s, 2);
  assert.equal(decide().run, true);
  assert.equal(rounds(s).length, 2);
  ageRounds(s, 119);
  assert.deepEqual(pickGate(decide()), { due: true, run: false, blocked: 'too_soon', failures: 2 });
  for (let n = 0; n < 4; n += 1) { ageRounds(s, 24 * 60); decide(); }
  assert.equal(rounds(s).length, 6);
  ageRounds(s, 239);
  assert.equal(decide().run, false, '最长 4 小时');
  ageRounds(s, 2);
  world(s, { omit: ['PR'] });
  assert.equal(decide().run, true);
  const last = rounds(s).at(-1);
  assert.equal(last.failure, null);
  assert.deepEqual(pickRun(worldState(s).runs[0]), { request_key: `run-${last.round_id}`, selection_id: SELECTION.claude,
    coverage_status: 'partial', coverage_code: 'coverage_incomplete', pending_count: 1, import_count: 0, delivery_status: 'accepted_with_gaps' });
  assert.deepEqual(worldState(s).runs[0].pending.map(p => p.reason), ['extraction_pending']);
  assert.deepEqual(worldState(s).runs[0].issues, [{ code: 'extraction_pending' }]);
});

// ---------- Claude Code 连 world 的调用先预检 ----------

// 准备、送出、回执三次带 --plugin-dir 的调用，先用 stream-json 的 initialize、mcp_status 两个控制请求问 world 的状态：
// connected 才写提示词；needs-auth、failed、列表里没有 world 就不写提示词、关掉标准输入，这一次记 world_unavailable，
// 用量记 0、请求数记 0（没调模型）；pending 每秒再问，问到时限还是 pending 按 mcp_pending 记。
const ZERO = { input_tokens: 0, cached_input_tokens: 0, output_tokens: 0 };
for (const status of ['needs-auth', 'failed', 'missing']) {
  test(`claude: 准备之前 world 是 ${status}：不写提示词、不调模型，记 world_unavailable/mcp_${status}，用量 0`, t => {
    const s = sandbox(t);
    world(s, { decide: { 里程碑A: MILESTONE }, mcp: { prepare: [status] } });
    conversation(s, 'claude');
    hook(s);
    const [prepare, ...rest] = calls(s);
    assert.deepEqual(rest, [], '这一轮停在准备');
    assert.equal(prepare.kind, 'prepare');
    assert.deepEqual(prepare.control, ['initialize', 'mcp_status']);
    assert.equal(prepare.stdin, null, '替身没收到提示词');
    assert.deepEqual(prepare.tool_calls, []);
    const [round] = rounds(s);
    assert.deepEqual(round.failure, { class: 'world_unavailable', detail: `mcp_${status}` });
    assert.deepEqual(pickCall(round.calls[0]), { kind: 'prepare', exit_code: 0, timed_out: false,
      failure: { class: 'world_unavailable', detail: `mcp_${status}` }, usage: ZERO, requests: 0, visible_tools: null });
    assert.deepEqual(round.usage, ZERO);
    assert.equal(queue(s, 'claude').length, 6);
    assert.deepEqual(results(s), []);
    assert.equal(existsSync(join(s.home, 'round.lock')), false);
  });
}

test('claude: 送出之前 world 掉成 needs-auth：送出那次不写提示词，判断已落盘、留到下一轮送；回执之前掉线时回执记 not_called', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, mcp: { send: ['needs-auth'] } });
  conversation(s, 'claude');
  hook(s);
  assert.deepEqual(calls(s).map(c => [c.kind, c.stdin === null]), [['prepare', false], ['judge', false], ['send', true]]);
  const [round] = rounds(s);
  assert.deepEqual(round.failure, { class: 'world_unavailable', detail: 'mcp_needs-auth' });
  assert.deepEqual(round.calls.at(-1).requests, 0);
  assert.deepEqual(worldState(s).ingests, []);
  assert.equal(results(s).length, 2, '判成非 null 的两条已落盘，下一轮原样送');

  const s2 = sandbox(t);
  world(s2, { decide: { 里程碑A: MILESTONE }, mcp: { report: ['failed'] } });
  conversation(s2, 'claude');
  hook(s2);
  const made = calls(s2);
  assert.deepEqual(made.map(c => [c.kind, c.stdin === null]), [['prepare', false], ['judge', false], ['send', false], ['report', true]]);
  const [other] = rounds(s2);
  assert.deepEqual(other.report, { status: 'not_called' });
  assert.deepEqual(other.calls.at(-1).failure, { class: 'world_unavailable', detail: 'mcp_failed' });
  assert.deepEqual(worldState(s2).runs, []);
});

test('claude: world 先是 pending、后来 connected：每秒再问一次，连上了照常跑完', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, mcp: { prepare: ['pending', 'pending', 'connected'] } });
  conversation(s, 'claude');
  const elapsed = hook(s);
  const [prepare] = calls(s);
  assert.deepEqual(prepare.control, ['initialize', 'mcp_status', 'mcp_status', 'mcp_status']);
  assert.equal(typeof prepare.stdin, 'string');
  assert.ok(elapsed >= 2000, `问三次之间各隔一秒，用了 ${elapsed} ms`);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
  assert.equal(rounds(s)[0].failure, null);
});

test('claude: 这次调用只剩几秒、world 第一次答 pending：照样再问，连上了照常跑完，不记成 mcp_pending', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, mcp: { prepare: ['pending', 'connected'] } });
  conversation(s, 'claude');
  // 一轮时限 8 秒时准备那次只有 2 秒。
  hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '8' } });
  const [prepare] = calls(s);
  assert.deepEqual(prepare.control, ['initialize', 'mcp_status', 'mcp_status']);
  assert.equal(typeof prepare.stdin, 'string');
  assert.notDeepEqual(rounds(s)[0].calls[0].failure, { class: 'world_unavailable', detail: 'mcp_pending' });
});

test('claude: world 一直 pending：问到时限（这次调用的时限减 10 秒，最少 5 秒、最多 45 秒）就停，记 world_unavailable/mcp_pending，不写提示词', t => {
  const s = sandbox(t);
  world(s, { mcp: { prepare: ['pending'] } });
  conversation(s, 'claude');
  // 一轮时限 60 秒时准备那次最多 15 秒，预检最多问 5 秒。
  const elapsed = hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '60' } });
  const [prepare] = calls(s);
  assert.equal(prepare.stdin, null);
  assert.ok(prepare.control.length >= 5 && prepare.control.length <= 8, `问了 ${prepare.control.length - 1} 次`);
  assert.ok(elapsed >= 4000 && elapsed < 14000, `用了 ${elapsed} ms`);
  const [round] = rounds(s);
  assert.deepEqual(round.failure, { class: 'world_unavailable', detail: 'mcp_pending' });
  assert.deepEqual([round.calls[0].timed_out, round.calls[0].requests, round.calls[0].usage], [false, 0, ZERO]);
});

// 预检本身出错（不答 mcp_status、答了出错、在 initialize 时就退出）不当成 world 不可用：不写提示词，照现在输出读不出的路记 other。
// 不答的等 10 秒（真 CLI 0.1–0.2 秒就回）。
for (const [mode, label] of [['silent', '一直不答 mcp_status'], ['error', '答的 mcp_status 是出错'], ['exit', '在 initialize 时就退出']]) {
  test(`claude: 预检出错（${label}）：不写提示词，记 other/output_unreadable，不记 world_unavailable`, t => {
    const s = sandbox(t);
    world(s, { mcp: { prepare: [mode] } });
    conversation(s, 'claude');
    hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '60' } });
    const [prepare, ...rest] = calls(s);
    assert.deepEqual(rest, []);
    assert.equal(prepare.stdin, null);
    const [round] = rounds(s);
    assert.deepEqual(round.failure, { class: 'other', detail: 'output_unreadable' });
    assert.equal(round.calls[0].requests, null, '不知道调没调模型，照旧记 null');
    assert.equal(queue(s, 'claude').length, 6);
  });
}

test('claude: world connected、模型那边卡住：照旧到时限停掉，记 other/timeout', t => {
  const s = sandbox(t);
  world(s, { fail: { prepare: 'hang' } });
  conversation(s, 'claude');
  hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '8' } });
  const [prepare] = calls(s);
  assert.equal(typeof prepare.stdin, 'string', '连上了，提示词照写');
  const [round] = rounds(s);
  assert.deepEqual(round.failure, { class: 'other', detail: 'timeout' });
  assert.deepEqual(round.calls.map(c => [c.kind, c.timed_out]), [['prepare', true]]);
});

const pickGate = ({ due, run, blocked, failures }) => ({ due, run, blocked, failures });

// 登录类失败（login_invalid、world_unavailable）不翻倍：最近一轮是登录类的，下一轮照旧隔 30 分钟；
// 数连续失败轮数时登录类的轮不算，也不打断，别的类照旧翻倍（本人 2026-11-19 定）。
// 每一轮的记录里写上下一轮最早几点（next_round_at），日进展查漏照它报。
const SCENARIOS = { login: { fail: { judge: 'login' } }, world: { fail: { prepare: 'world_down' } },
  other: { fail: { prepare: 'garbage' } }, network: { fail: { judge: 'network' } } };
const failRounds = (s, kinds) => {
  const decide = decideWith(s);
  for (const kind of kinds) {
    ageRounds(s, 24 * 60);
    world(s, SCENARIOS[kind]);
    assert.equal(decide('SessionEnd').run, true);
  }
  return decide;
};
const waitsMinutes = (s, decide, minutes) => {
  const last = rounds(s).at(-1);
  assert.equal(Date.parse(last.next_round_at) - Date.parse(last.started_at), minutes * 60000, `记录里的下一轮最早是开始后 ${minutes} 分钟`);
  ageRounds(s, minutes - 1);
  assert.equal(decide('SessionEnd').run, false, `不到 ${minutes} 分钟不起`);
  ageRounds(s, 2);
  world(s, {});
  assert.equal(decide('SessionEnd').run, true, `过了 ${minutes} 分钟就起`);
};
for (const [kinds, minutes, expected] of [
  [['login'], 30, 'login_invalid'],
  [['login', 'login', 'login', 'login'], 30, 'login_invalid'],
  [['other'], 60, 'other'],
  [['world', 'world', 'world', 'world'], 30, 'world_unavailable'],
  [['other', 'other', 'other', 'other'], 240, 'other'],
  [['network', 'login', 'network'], 120, 'network'],
  [['other', 'other', 'other', 'login'], 30, 'login_invalid'],
  [['other', 'login', 'world', 'other', 'other'], 240, 'other']]) {
  test(`间隔：连续失败 ${kinds.join('、')} 之后隔 ${minutes} 分钟`, t => {
    const s = sandbox(t);
    conversation(s, 'claude');
    const decide = failRounds(s, kinds);
    assert.deepEqual(rounds(s).map(r => r.failure?.class), kinds.map(k => ({ login: 'login_invalid', world: 'world_unavailable' })[k] ?? k));
    assert.equal(rounds(s).at(-1).failure.class, expected);
    waitsMinutes(s, decide, minutes);
    assert.equal(rounds(s).at(-1).failure, null);
    assert.equal(Date.parse(rounds(s).at(-1).next_round_at) - Date.parse(rounds(s).at(-1).started_at), 30 * 60000, '成功之后回到 30 分钟');
  });
}

test('同一时间只跑一轮：锁新的就不起，比时限再老一截的锁删掉重来', t => {
  const s = sandbox(t);
  conversation(s, 'claude');
  mkdirSync(join(s.home, 'round.lock'));
  hook(s);
  assert.deepEqual(calls(s), []);
  assert.deepEqual(rounds(s), []);
  const old = new Date(Date.now() - 31 * 60000);
  utimesSync(join(s.home, 'round.lock'), old, old);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report']);
  assert.equal(existsSync(join(s.home, 'round.lock')), false);
});

test('一轮跑到一半锁被别的轮接手（判为无主）：这一轮结束时不删别人的锁', t => {
  const s = sandbox(t);
  world(s, { take_lock: 'judge' });
  conversation(s, 'claude');
  hook(s);
  assert.equal(rounds(s).length, 1);
  const owner = JSON.parse(readFileSync(join(s.home, 'round.lock', 'owner'), 'utf8'));
  assert.equal(owner.round_id, 'other-round');
});

// 判断那次调用本身失败、又不是登录或网络的问题（卡住到这次调用的时限被停掉、输出读不出），紧接着发一次探针。
// 每次判断调用都这样坏（探针也坏）是环境的问题：这一轮记探针的失败、到此为止，这一批什么都不记、留在队列。
for (const [mode, detail] of [['hang', 'timeout'], ['garbage', 'output_unreadable']]) {
  test(`判断那次调用 ${detail}、探针也 ${detail}：这一轮记 other/${detail}、到此为止，这一批不记 judge_failures、留在队列，锁放掉`, t => {
    const s = sandbox(t);
    world(s, { fail: { judge: mode } });
    conversation(s, 'claude');
    const elapsed = hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '8' } });
    assert.ok(elapsed < 8000, `用了 ${elapsed} ms`);
    const [round] = rounds(s);
    assert.deepEqual(round.failure, { class: 'other', detail });
    assert.deepEqual(round.failed_batches, []);
    assert.deepEqual(round.calls.map(c => [c.kind, c.timed_out]), [['prepare', false], ['judge', mode === 'hang'], ['probe', mode === 'hang']]);
    assert.deepEqual(results(s), []);
    assert.equal(queue(s, 'claude').length, 6);
    assert.equal(existsSync(join(s.home, 'round.lock')), false);
  });
}

// 一次判断最多给 limit/4（硬时限 20 秒时是 5 秒），还要给送出和回执留时间：前面的调用用掉了时间，后面那批就给不满。
// 给不满的那次超时不算这一批的：不发探针、不记 judge_failures，当时间不够，不再起新的一批，照常报回执。
// 替身的准备先等 4 秒、每次判断先等 3.5 秒；31 条装成两批，第二批（只有一条）一直不答，它只剩 3 到 4 秒。
test('后面那批没给满时间就超时：不算这一批的，不发探针、不记 judge_failures，当时间不够，照常报回执', t => {
  const s = sandbox(t);
  world(s, { hang: ['慢的这一条'], slow: { prepare: 4, judge: 3.5 } });
  const texts = Array.from({ length: 31 }, (_, n) => `第 ${n} 条`);
  texts[30] = '慢的这一条';
  transcript(s, 'claude', texts.map(text => ['user', text]));
  hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '20' } });
  const [round] = rounds(s);
  assert.equal(round.failure, null);
  assert.deepEqual(round.failed_batches, []);
  assert.deepEqual(round.calls.map(c => [c.kind, c.timed_out]), [['prepare', false], ['judge', false], ['judge', true], ['report', false]]);
  assert.ok(round.calls[2].seconds < 5, `第二批给了 ${round.calls[2].seconds} 秒`);
  assert.deepEqual(results(s), [], '第一批判成 null 已落地；第二批什么都不记');
  assert.deepEqual(queue(s, 'claude').map(e => e.value.text), ['慢的这一条']);
});

test('一轮最多 5 批、每批 30 条候选；剩下的留到下一轮，回执报积压条数、只列最早的 20 条', t => {
  const s = sandbox(t);
  transcript(s, 'claude', Array.from({ length: 180 }, (_, n) => ['user', `第 ${n} 条消息`]));
  hook(s);
  const made = calls(s);
  assert.deepEqual(made.map(c => c.kind), ['prepare', 'judge', 'judge', 'judge', 'judge', 'judge', 'report']);
  assert.deepEqual(made.slice(1, 6).map(c => judged(c).length), [30, 30, 30, 30, 30]);
  // 按计划的排序键：入队时刻、上报时刻、item_id（同 round.jq 的 plan）。
  const order = e => [e.first_seen_at, e.reported_at, e.item_id];
  const left = queue(s, 'claude').map(e => e.value).sort((a, b) => {
    const [x, y] = [order(a), order(b)];
    for (let i = 0; i < 3; i += 1) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1;
    return 0;
  });
  assert.equal(left.length, 30);
  const [run] = worldState(s).runs;
  assert.equal(run.pending_count, 30);
  // 比的时候带上排序键：对不上时一眼看出是哪一边排错了。
  const byId = new Map(left.map(e => [e.item_id, e]));
  const keys = rows => rows.map(e => ({ item_id: e.item_id, item_version: e.item_version, first_seen_at: byId.get(e.item_id)?.first_seen_at,
    reported_at: byId.get(e.item_id)?.reported_at }));
  assert.ok(run.pending.every(p => p.reason === 'extraction_pending'));
  assert.deepEqual(keys(run.pending), keys(left.slice(0, 20)), '服务端只要求至少一条、条数照实报；逐条照抄 200 条太贵');
  assert.equal(rounds(s)[0].nulls, 150);
});

test('一批原文合计最多 60000 字：条数没到 100 也另起一批', t => {
  const s = sandbox(t);
  transcript(s, 'claude', Array.from({ length: 30 }, (_, n) => ['user', `第 ${n} 条` + '长'.repeat(5000)]));
  hook(s);
  const made = calls(s).filter(c => c.kind === 'judge');
  assert.deepEqual(made.map(c => judged(c).length), [11, 11, 8]);
  assert.ok(made.every(c => judged(c).reduce((sum, e) => sum + e.text.length, 0) <= 60000));
  assert.equal(queue(s, 'claude').length, 0);
});

test('很长的原文只交头尾给判断，队列里的原文不动', t => {
  const s = sandbox(t);
  const long = `开头${'中'.repeat(20000)}结尾`;
  transcript(s, 'claude', [['user', long]]);
  hook(s, { event: 'Stop' });
  assert.equal(queue(s, 'claude')[0].value.text, long);
  hook(s);
  const [, judge] = calls(s);
  const [entry] = judged(judge);
  assert.equal(entry.truncated, long.length);
  assert.ok(entry.text.startsWith('开头') && entry.text.endsWith('结尾') && entry.text.includes(`[中间省略 ${long.length - 8000} 字]`));
  assert.ok(entry.text.length < 8100);
});

// 每个会话组带第一条候选之前 3 条、最后一条候选之后 3 条（前后文，只供阅读，不带 key），一批放不下拆开时前后文可以重叠；
// 前后文超过 1500 字只交头 1000 字和尾 500 字。每条都带 reported_at：借来的钟点要按写明它的那一条换算。
test('按会话分组：候选带 key，前后各带 3 条前后文；拆成两批时前后文重叠，长的前后文只交头尾', t => {
  const s = sandbox(t);
  const long = `长前文开头${'文'.repeat(2990)}长前文结尾`;
  const messages = Array.from({ length: 34 }, (_, n) => ['user', n === 29 ? long : `第 ${n} 条消息`]);
  transcript(s, 'claude', messages);
  hook(s);
  const [first, second] = calls(s).filter(c => c.kind === 'judge');
  const texts = call => call.batch.sessions[0].entries.map(e => [e.key ?? null, e.text]);
  assert.deepEqual(first.batch.sessions.map(g => g.session), ['s1']);
  assert.deepEqual(texts(first), [...messages.slice(0, 30).map(([, text], n) => [String(n + 1), text]),
    ...messages.slice(30, 33).map(([, text]) => [null, text])], '第一批：30 条候选，后面 3 条前后文');
  const [a, b, c, ...rest] = second.batch.sessions[0].entries;
  assert.deepEqual([a, b].map(e => [e.key ?? null, e.text]), [[null, '第 27 条消息'], [null, '第 28 条消息']]);
  assert.equal('key' in c, false);
  assert.equal(c.truncated, long.length);
  assert.equal(c.text, `${long.slice(0, 1000)}\n[中间省略 ${long.length - 1500} 字]\n${long.slice(-500)}`, '前后文只交头 1000 字、尾 500 字');
  assert.deepEqual(rest.map(e => [e.key, e.text]), messages.slice(30).map(([, text], n) => [String(n + 1), text]));
  assert.ok([...first.batch.sessions[0].entries, ...second.batch.sessions[0].entries].every(e => /^\d{4}-\d{2}-\d{2}T/.test(e.reported_at)),
    '候选和前后文都带 reported_at');
  assert.equal(judged(first)[29].text, long, '当候选时照常交全文（不到 8000 字）');
  assert.deepEqual(queue(s, 'claude'), []);
});

// 决定六第 1 条：同一轮里同一件事只送一次。前几批交出的非 null 结论带进后面的批。
// 交出的结论是模型写的，里面就算有 {{batch}} 这样的字样也原样放进提示词，不会被当成占位符再换一次。
test('同一轮第二批的提示词里有第一批交出的结论', t => {
  const s = sandbox(t);
  const odd = item('【ac-1】里程碑A 完成，原文里写着 {{batch}}');
  world(s, { decide: { 里程碑A: odd } });
  transcript(s, 'claude', Array.from({ length: 31 }, (_, n) => ['user', n === 0 ? '里程碑A 已完成' : `第 ${n} 条消息`]));
  hook(s);
  const [first, second] = calls(s).filter(c => c.kind === 'judge');
  assert.deepEqual(first.submitted, []);
  assert.deepEqual(second.submitted, [{ target_ref: odd.target_ref, value: odd.value, occurred_at: odd.occurred_at }]);
  assert.equal(second.stdin.split('```json').length - 1, 3, '目标、本轮已交出、这一批，各一个代码块');
});

// 决定六第 2 条：world 按 occurred_at_missing 拒收没有时刻的结果，启动脚本落盘前先改成 null。
test('非 null 的判断没有 occurred_at：落盘前改成 null，记 dropped，不送出', t => {
  const s = sandbox(t);
  const timeless = item('【ac-1】里程碑A 完成（没写时刻）');
  delete timeless.occurred_at;
  world(s, { decide: { 里程碑A: timeless, 里程碑B: MILESTONE } });
  transcript(s, 'claude', [['user', '里程碑A 已完成'], ['user', '里程碑B 已完成']]);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
  const lines = delivered(s, 'claude');
  const timelessLine = lines.find(l => l.status === 'dropped');
  assert.deepEqual([timelessLine.code, lines.filter(l => l.status === 'imported').length], ['occurred_at_missing', 1]);
  assert.deepEqual(worldState(s).ingests.flatMap(i => i.increment.items).map(e => e.value), [MILESTONE.value], '没时刻的那条不送');
  assert.deepEqual(rounds(s)[0].mismatches.map(m => [m.reason, m.call]), [['occurred_at_missing', 'judge']]);
});

// 决定六第 3 条：回复解析不了，整批留在队列，记进 rounds/，接着判下一批；不送半批。
test('第一批的回复解析不了：这一批留在队列、记进 rounds/，第二批照常判、照常送；下一轮重判第一批', t => {
  const s = sandbox(t);
  world(s, { unreadable: ['第 0 条'], decide: { '第 31 条': MILESTONE } });
  transcript(s, 'claude', Array.from({ length: 34 }, (_, n) => ['user', `第 ${n} 条消息`]));
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'judge', 'send', 'report']);
  const [round] = rounds(s);
  assert.equal(round.failure, null, '一批答坏了不算这一轮失败');
  assert.deepEqual(round.failed_batches.map(f => [f.batch, f.detail, f.items.length]), [[1, 'answer_unreadable', 30]]);
  assert.deepEqual(queue(s, 'claude').map(e => e.value.text).sort(), Array.from({ length: 30 }, (_, n) => `第 ${n} 条消息`).sort());
  assert.deepEqual(results(s).map(r => [Object.hasOwn(r.value, 'result'), r.value.judge_failures]), Array.from({ length: 30 },
    () => [false, [{ reason: 'answer_unreadable', round_id: round.round_id, alone: false }]]), '答坏的那一批不落判断，各记一笔失败');
  assert.deepEqual(worldState(s).ingests.flatMap(i => i.increment.items).map(e => e.value), [MILESTONE.value]);
  assert.equal(worldState(s).runs[0].pending_count, 30);
  clearCalls(s);
  world(s, {});
  // 有一批答坏，这一轮在两轮的间隔里按失败算：隔 60 分钟才起下一轮。
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report']);
  assert.equal(judged(calls(s)[1]).length, 30);
  assert.deepEqual(queue(s, 'claude'), []);
});

test('准备读到的选择已变或目标为空：整轮停在准备，不判断', t => {
  for (const [label, options, detail] of [['选择已撤销', { selection: { status: 'revoked' } }, 'selection_changed'],
    ['选择换了版本', { selection: { version: 2 } }, 'selection_changed'], ['目标为空', { targets: [] }, 'targets_empty']]) {
    const s = sandbox(t);
    world(s, {}, options);
    conversation(s, 'claude');
    hook(s);
    assert.deepEqual(calls(s).map(c => c.kind), ['prepare'], label);
    assert.deepEqual(rounds(s)[0].failure, { class: 'other', detail }, label);
    assert.equal(queue(s, 'claude').length, 6, label);
    assert.deepEqual(worldState(s).runs, [], label);
  }
});

// ---------- 规则、前文存放与可判时机（ADR-0025 决定一、「前后文从哪来」） ----------

// 本人机器上打开 300 字规则：config.json 顶层的 screen_short。
function screenOn(s) {
  const file = join(s.home, 'config.json');
  writeFileSync(file, JSON.stringify({ ...JSON.parse(readFileSync(file, 'utf8')), screen_short: true }));
}
// 队列里条目的入队时刻往前挪（filter 选哪几条）。
function ageQueue(s, agent, minutes, filter = () => true) {
  const dir = join(s.home, 'queue', ...FORMAT[agent].split('/'));
  for (const name of readdirSync(dir)) {
    const entry = JSON.parse(readFileSync(join(dir, name), 'utf8'));
    if (!filter(entry)) continue;
    entry.first_seen_at = new Date(Date.parse(entry.first_seen_at) - minutes * 60000).toISOString().replace(/\.\d{3}Z$/, 'Z');
    writeFileSync(join(dir, name), JSON.stringify(entry));
  }
}
// 会话的 key：位置文件名，即会话文件路径的 SHA-256。
const sessionKey = (s, agent) => createHash('sha256').update(s.transcript[agent]).digest('hex');
const contextDir = (s, agent) => join(s.home, 'context', ...FORMAT[agent].split('/'));
const contextFiles = (s, agent) => existsSync(contextDir(s, agent)) ? readdirSync(contextDir(s, agent)) : [];
const contextOf = (s, agent) => contextFiles(s, agent).map(name => JSON.parse(readFileSync(join(contextDir(s, agent), name), 'utf8')));
const entriesOf = call => call.batch.sessions.flatMap(g => g.entries).map(e => [e.key ?? null, e.text]);
const LONG = `里程碑A 的进展：${'细节'.repeat(150)}`;
const EMOJI = '😀'.repeat(150);
const SHORT = '短'.repeat(299);

test('规则开着：用户消息和不到 300 字（按 UTF-16 码元数）的答复挡下，记 screened，只当前后文', t => {
  const s = sandbox(t);
  screenOn(s);
  world(s, { decide: { 里程碑A: MILESTONE } });
  transcript(s, 'claude', [['user', '里程碑A 进展如何'], ['assistant', SHORT], ['user', '再展开说说'], ['assistant', LONG], ['user', '好的'],
    ['assistant', EMOJI]]);
  hook(s);
  const made = calls(s);
  assert.deepEqual(made.map(c => c.kind), ['prepare', 'judge', 'send', 'report']);
  // 150 个表情是 150 个码点、300 个 UTF-16 码元：按码元数算，不挡。
  assert.deepEqual(entriesOf(made[1]), [[null, '里程碑A 进展如何'], [null, SHORT], [null, '再展开说说'], ['1', LONG], [null, '好的'], ['2', EMOJI]]);
  const lines = delivered(s, 'claude');
  assert.deepEqual(lines.filter(l => l.status === 'screened').map(l => l.by).sort(), ['rule:short', 'rule:user', 'rule:user', 'rule:user']);
  assert.ok(lines.filter(l => l.status === 'screened').every(l => l.import_id === null && l.round_id === rounds(s)[0].round_id));
  // 挡下的也带会话和行号（队列条目原样取），每周复核按它们从会话文件找回原文。
  assert.deepEqual(lines.filter(l => l.status === 'screened').map(l => l.line).sort(), [1, 2, 3, 5]);
  assert.ok(lines.every(l => l.session === sessionKey(s, 'claude')));
  assert.deepEqual(lines.filter(l => l.status !== 'screened').map(l => l.status).sort(), ['imported', 'null']);
  assert.deepEqual(queue(s, 'claude'), []);
  assert.equal(rounds(s)[0].screened, 4);
  assert.equal(rounds(s)[0].taken, 2);
});

test('规则关着（缺省）：用户消息和短答复也是候选', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑A 进展如何'], ['assistant', SHORT]]);
  hook(s);
  assert.deepEqual(entriesOf(calls(s)[1]), [['1', '里程碑A 进展如何'], ['2', SHORT]]);
  assert.ok(delivered(s, 'claude').every(l => l.status === 'null'));
});

test('前文存放：判完或挡下的条目原文留在本机，下一轮的候选从这里取前文；只留最后 3 条；会话结束、队列清空后删掉', t => {
  const s = sandbox(t);
  screenOn(s);
  const first = [['user', '里程碑A 进展如何'], ['assistant', SHORT], ['user', '再展开说说'], ['assistant', LONG], ['user', '好的'], ['assistant', EMOJI]];
  transcript(s, 'claude', first);
  hook(s, { event: 'Stop' });
  // 会话静默满 30 分钟：最新一条的入队时刻也过了 30 分钟，候选都可判。
  ageQueue(s, 'claude', 31);
  hook(s, { event: 'Stop' });
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report']);
  assert.deepEqual(queue(s, 'claude'), []);
  const [kept] = contextOf(s, 'claude');
  assert.deepEqual(kept.map(e => [e.role, e.text, e.line]), [['assistant', LONG, 4], ['user', '好的', 5], ['assistant', EMOJI, 6]],
    '按行号只留最后 3 条');
  assert.deepEqual(Object.keys(kept[0]).sort(), ['item_id', 'item_version', 'line', 'reported_at', 'role', 'text']);
  // 会话续上：又来了一问一答。
  clearCalls(s);
  transcript(s, 'claude', [...first, ['user', '里程碑B 呢'], ['assistant', `里程碑B 的进展：${'细节'.repeat(150)}`]]);
  hook(s, { event: 'Stop' });
  ageQueue(s, 'claude', 31);
  ageRounds(s, 31);
  hook(s, { event: 'Stop' });
  const [, judge] = calls(s);
  assert.deepEqual(entriesOf(judge), [[null, '好的'], [null, EMOJI], [null, '里程碑B 呢'], ['1', `里程碑B 的进展：${'细节'.repeat(150)}`]],
    '前文里的两条已经不在队列，取自前文存放');
  assert.deepEqual(contextOf(s, 'claude')[0].map(e => e.line), [6, 7, 8]);
  // 会话结束：没有新内容，队列已空，前文存放删掉。
  if (!windows) assert.equal(statSync(contextDir(s, 'claude')).mode & 0o777, 0o700, '和队列一样只有本人能读');
  hook(s);
  assert.deepEqual(contextFiles(s, 'claude'), []);
});

// 判断次序乱了（某批答坏、漏判、被 world 拒后重判）时，后面先判完的候选不能把前面那条还没判完的候选要用的前文挤掉：
// 前文存放留按行号的最后 3 条，加上队列里每条还没判完的条目前面紧挨着的 3 条；它判完以后多留的清掉。
for (const [label, scenario] of [['漏判', () => ({ omit: ['要重判'] })],
  ['判了非 null、送出被 world 拒', x => ({ decide: { 要重判: MILESTONE }, reject: { [key(x)]: 'criterion_unlinked' } })]]) {
  test(`前文存放（${label}）：前一条候选没判完、后面几条先判完，下一轮重判它时前面紧挨的 3 条前文都还在；它判完后多留的清掉`, t => {
    const s = sandbox(t);
    const first = [['user', '第 0 条'], ['assistant', '第 1 条'], ['user', '第 2 条']];
    transcript(s, 'claude', first);
    hook(s, { event: 'Stop' });
    ageQueue(s, 'claude', 31);
    hook(s, { event: 'Stop' });
    assert.deepEqual(contextOf(s, 'claude')[0].map(e => e.line), [1, 2, 3]);
    // 会话续上：又来了 4 条。第一条这一轮没判完，后面 3 条判完。
    const more = [...first, ['assistant', '里程碑A 这一条要重判'], ['user', '第 4 条'], ['assistant', '第 5 条'], ['user', '第 6 条']];
    transcript(s, 'claude', more);
    hook(s, { event: 'Stop' });
    const x = queue(s, 'claude').map(e => e.value).find(e => e.text === more[3][1]);
    world(s, scenario(x));
    ageQueue(s, 'claude', 31);
    ageRounds(s, 31);
    hook(s, { event: 'Stop' });
    assert.deepEqual(queue(s, 'claude').map(e => e.value.text), [x.text]);
    assert.deepEqual(contextOf(s, 'claude')[0].map(e => e.line), [1, 2, 3, 5, 6, 7], '它前面的 3 条没被后面先判完的挤掉');
    clearCalls(s);
    world(s, {});
    ageRounds(s, 31);
    hook(s, { event: 'Stop' });
    assert.deepEqual(entriesOf(calls(s).find(c => c.kind === 'judge')), more.map(([, text], n) => [n === 3 ? '1' : null, text]));
    assert.deepEqual(queue(s, 'claude'), []);
    assert.deepEqual(contextOf(s, 'claude')[0].map(e => e.line), [5, 6, 7], '它判完了，多留的清掉，按行号只留最后 3 条');
  });
}

test('可判时机：候选后面有 3 条、会话结束或会话静默 30 分钟才判；起轮看最早一条可判候选等没等满 30 分钟', t => {
  const s = sandbox(t);
  const decisionFile = join(s.root, 'decision.json');
  const decide = event => {
    hook(s, { event, env: { WORLD_CAPTURE_DECISION_FILE: decisionFile } });
    return JSON.parse(readFileSync(decisionFile, 'utf8'));
  };
  transcript(s, 'claude', [['user', '第 0 条'], ['assistant', '第 1 条'], ['user', '第 2 条']]);
  assert.deepEqual(pickDue(decide('Stop')), { due: false, reason: null, queued: 3, judgeable: 0 });
  // 最早一条等满了 30 分钟，但它后面只有 2 条、会话还在说话：不可判，不起轮（原来的规则会起）。
  ageQueue(s, 'claude', 31, e => e.text === '第 0 条');
  assert.deepEqual(pickDue(decide('Stop')), { due: false, reason: null, queued: 3, judgeable: 0 });
  transcript(s, 'claude', [['user', '第 0 条'], ['assistant', '第 1 条'], ['user', '第 2 条'], ['assistant', '第 3 条']]);
  assert.deepEqual(pickDue(decide('Stop')), { due: true, reason: 'waited', queued: 4, judgeable: 1 });
  const [, judge] = calls(s);
  assert.deepEqual(entriesOf(judge), [['1', '第 0 条'], [null, '第 1 条'], [null, '第 2 条'], [null, '第 3 条']], '只判可判的那条，后 3 条当后文');
  assert.deepEqual(queue(s, 'claude').map(e => e.value.text).sort(), ['第 1 条', '第 2 条', '第 3 条']);
  // 会话结束：剩下的都可判；起轮还要过两轮之间的间隔。
  clearCalls(s);
  ageRounds(s, 31);
  assert.deepEqual(pickDue(decide('SessionEnd')), { due: true, reason: 'session_end', queued: 3, judgeable: 3 });
  assert.deepEqual(judged(calls(s)[1]).map(e => e.text), ['第 1 条', '第 2 条', '第 3 条']);
  assert.deepEqual(queue(s, 'claude'), []);
});
const pickDue = ({ due, reason, queued, judgeable }) => ({ due, reason, queued, judgeable });
const decideWith = s => (event, env = {}) => {
  const file = join(s.root, 'decision.json');
  hook(s, { event, env: { WORLD_CAPTURE_DECISION_FILE: file, ...env } });
  return JSON.parse(readFileSync(file, 'utf8'));
};

// Claude 被杀、Codex 的 SessionEnd 没拉起程序时，ended_at 一直记不上；前文存放不能因此一直留着全文原文。
test('前文存放：会话一直没记上 ended_at，队列里也没它的条目了，文件超过 24 小时没改过就删；队列里还有就留着', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '第 0 条'], ['assistant', '第 1 条']]);
  hook(s, { event: 'Stop' });
  ageQueue(s, 'claude', 31);
  hook(s, { event: 'Stop' });
  assert.deepEqual(queue(s, 'claude'), []);
  const [name] = contextFiles(s, 'claude');
  const file = join(contextDir(s, 'claude'), name);
  const touch = hours => { const at = new Date(Date.now() - hours * 3600000); utimesSync(file, at, at); };
  // 会话还在说话：又来了一条，还不可判，留在队列。
  transcript(s, 'claude', [['user', '第 0 条'], ['assistant', '第 1 条'], ['user', '第 2 条']]);
  hook(s, { event: 'Stop' });
  assert.equal(queue(s, 'claude').length, 1);
  touch(25);
  hook(s, { event: 'Stop' });
  assert.deepEqual(contextFiles(s, 'claude'), [name], '队列里还有这个会话的条目，再老也留着');
  // 那一条判完，队列空了。
  ageQueue(s, 'claude', 31);
  ageRounds(s, 31);
  hook(s, { event: 'Stop' });
  assert.deepEqual(queue(s, 'claude'), []);
  touch(23);
  hook(s, { event: 'Stop' });
  assert.deepEqual(contextFiles(s, 'claude'), [name], '不到 24 小时留着');
  touch(25);
  hook(s, { event: 'Stop' });
  assert.deepEqual(contextFiles(s, 'claude'), [], '超过 24 小时删掉');
});

test('会话恢复以后，新的候选照常等后文：SessionStart 去掉位置文件里的 ended_at', t => {
  const s = sandbox(t);
  const decide = decideWith(s);
  transcript(s, 'claude', [['user', '第 0 条']]);
  hook(s);
  assert.deepEqual(queue(s, 'claude'), []);
  decide('SessionStart');
  transcript(s, 'claude', [['user', '第 0 条'], ['assistant', '第 1 条']]);
  ageRounds(s, 31);
  assert.deepEqual(pickDue(decide('Stop')), { due: false, reason: null, queued: 1, judgeable: 0 }, '后面还没有 3 条、会话也没静默');
});

// 挡下的条目要等它后面那条候选判完落盘才落地：判断中途失败、某批答坏、超出批数或时间，没判到的候选下一轮再判时，
// 它前面挡下的还在队列里，不会已被挤出前文存放（只留最后 3 条）。
test('判断失败：候选前面挡下的条目不落地，留在队列；下一轮判这条候选时它们照样是前文', t => {
  const s = sandbox(t);
  screenOn(s);
  world(s, { fail: { judge: 'network' } });
  const messages = [['user', '里程碑A 进展如何'], ['assistant', SHORT], ['user', '再展开说说'], ['assistant', LONG]];
  transcript(s, 'claude', messages);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'judge'], '判断失败后的探针也失败，这一轮停下');
  assert.deepEqual(delivered(s, 'claude'), [], '一条都没落地');
  assert.equal(queue(s, 'claude').length, 4);
  assert.equal(rounds(s)[0].screened, 0);
  assert.deepEqual(contextFiles(s, 'claude'), []);
  clearCalls(s);
  world(s, { decide: { 里程碑A: MILESTONE } });
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(entriesOf(calls(s)[1]), messages.map(([, text], n) => [n === 3 ? '1' : null, text]));
  assert.equal(rounds(s)[1].screened, 3);
  assert.deepEqual(queue(s, 'claude'), []);
});

// 挡下的条目要等同一会话里排在它前面的候选都判完落盘：最后一条候选判失败时，它后面挡下的也不落地。
test('会话里最后一条候选判失败：它后面挡下的条目不落地，下一轮判它时照样是后文', t => {
  const s = sandbox(t);
  screenOn(s);
  world(s, { fail: { judge: 'network' } });
  const messages = [['user', '里程碑A 进展如何'], ['assistant', LONG], ['user', '好的'], ['assistant', SHORT], ['user', '谢谢'],
    ['assistant', '不客气']];
  transcript(s, 'claude', messages);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'judge'], '判断失败后的探针也失败，这一轮停下');
  assert.deepEqual(delivered(s, 'claude'), [], '会话已结束，候选后面挡下的 4 条也不落地');
  assert.equal(queue(s, 'claude').length, 6);
  assert.deepEqual(contextFiles(s, 'claude'), []);
  clearCalls(s);
  world(s, { decide: { 里程碑A: MILESTONE } });
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(entriesOf(calls(s)[1]), messages.slice(0, 5).map(([, text], n) => [n === 1 ? '1' : null, text]),
    '重判时后面紧挨着的 3 条都还在');
  assert.equal(rounds(s)[1].screened, 5);
  assert.deepEqual(queue(s, 'claude'), []);
});

// 前一条候选所在的批答坏、后一条候选判完时，夹在中间挡下的也不落地：前一条重判时它们还是后文。
test('一批答坏：这个会话里挡下的条目一条都不落地，第二批判完的照常；这一轮在间隔里按失败算', t => {
  const s = sandbox(t);
  screenOn(s);
  // 每条答复约 7900 字：7 条装满一批（6 万字只算候选），后 3 条另起一批。第一批答坏。
  const answer = n => `第 ${n} 答${'长'.repeat(7900)}`;
  const messages = Array.from({ length: 10 }, (_, n) => [['user', `第 ${n} 问`], ['assistant', answer(n)]]).flat();
  transcript(s, 'claude', messages);
  world(s, { unreadable: ['第 0 答'] });
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'judge', 'report']);
  const [round] = rounds(s);
  assert.deepEqual(round.failed_batches.map(f => [f.batch, f.items.length]), [[1, 7]]);
  assert.deepEqual(queue(s, 'claude').map(e => e.value.text).sort(),
    messages.filter((_, n) => n < 14 || n % 2 === 0).map(([, text]) => text).sort(),
    '第二批判完的 3 条送走；第一批的候选和这个会话里挡下的都留在队列');
  assert.deepEqual(delivered(s, 'claude').map(l => l.status), ['null', 'null', 'null']);
  assert.equal(round.screened, 0);
  // 一批答坏不算这一轮失败，但两轮的间隔按失败加倍：30 分钟后还不起，60 分钟后才起。
  const decide = decideWith(s);
  ageRounds(s, 31);
  assert.deepEqual(pickGate(decide('SessionEnd')), { due: true, run: false, blocked: 'too_soon', failures: 1 });
  clearCalls(s);
  world(s, {});
  ageRounds(s, 30);
  assert.equal(decide('SessionEnd').run, true);
  const [judge] = calls(s).filter(c => c.kind === 'judge');
  assert.deepEqual(entriesOf(judge).slice(0, 15), messages.slice(0, 15).map(([, text], n) => [n % 2 && n < 14 ? String((n + 1) / 2) : null, text]),
    '第一批的候选重判时，前面挡下的问题都还在，最后一条候选后面紧挨着的那个问题也在');
  assert.deepEqual(queue(s, 'claude'), []);
  assert.equal(rounds(s)[1].screened, 10);
});

// 答坏或漏判的候选不能一直留在队列、每轮拖着它所在的批：失败过的候选下一轮单独成一批（前后文照常带），
// 单独判满 3 次还失败就按 null 落盘，dropped 记 judge_failed。
const judgedTexts = s => calls(s).filter(c => c.kind === 'judge').map(c => judged(c).map(e => e.text));
// 探针：判断调用失败以后紧接着的那一次，替身看来也是判断，这一批只有一条内置的无害候选。
const PROBE = '好的，谢谢。';
const isProbe = call => call.kind === 'judge' && judged(call).map(e => e.text).join() === PROBE;
const withoutBatch = prompt => prompt.slice(0, prompt.lastIndexOf('```json'));

test('漏判的候选：下一轮单独成一批，新来的候选另成一批照常判完；单独判满 3 次还漏判，按 null 落盘、出队列', t => {
  const s = sandbox(t);
  world(s, { omit: ['漏判'] });
  const messages = [['user', '第 0 条'], ['assistant', '模型每次都漏判的这一条'], ['user', '第 2 条']];
  transcript(s, 'claude', messages);
  hook(s);
  const [x] = queue(s, 'claude').map(e => e.value);
  assert.equal(x.text, messages[1][1], '同一批的另两条照常判完');
  assert.deepEqual(resultFile(s, key(x)), { format: FORMAT.claude, item_id: x.item_id, item_version: x.item_version,
    judge_failures: [{ reason: 'unanswered', round_id: rounds(s)[0].round_id, alone: false }] });
  clearCalls(s);
  transcript(s, 'claude', [...messages, ['assistant', '第 3 条'], ['user', '第 4 条']]);
  ageRounds(s, 31);
  hook(s);
  assert.deepEqual(judgedTexts(s), [[x.text], ['第 3 条', '第 4 条']]);
  assert.deepEqual(entriesOf(calls(s)[1]).slice(0, 3), [[null, '第 0 条'], ['1', x.text], [null, '第 2 条']], '单独判也照常带前后文');
  assert.deepEqual(queue(s, 'claude').map(e => e.value.text), [x.text]);
  for (const n of [3, 4]) {
    clearCalls(s);
    ageRounds(s, 31);
    hook(s);
    assert.deepEqual(judgedTexts(s), [[x.text]], `第 ${n} 轮`);
  }
  assert.deepEqual(queue(s, 'claude'), []);
  assert.deepEqual(results(s), []);
  assert.deepEqual(delivered(s, 'claude').filter(l => l.item_id === x.item_id).map(l => [l.status, l.code, l.session, l.line]),
    [['dropped', 'judge_failed', x.session, x.line]]);
  assert.equal(rounds(s).at(-1).failure, null);
});

test('整批答坏：先照常整批再判一次；再坏就各自单独判，好的判完，坏的单独判满 3 次按 null 落盘；之后两轮的间隔恢复 30 分钟', t => {
  const s = sandbox(t);
  const decide = decideWith(s);
  world(s, { unreadable: ['答坏'] });
  const messages = [['user', '第 0 条'], ['assistant', '这一条让整批答坏'], ['user', '第 2 条']];
  transcript(s, 'claude', messages);
  hook(s);
  assert.deepEqual(rounds(s)[0].failed_batches.map(f => f.items.length), [3]);
  // 偶尔答坏一次多半不是哪一条的问题：整批照常再判一次，不拆成三次单独调用。
  clearCalls(s);
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(judgedTexts(s), [messages.map(([, text]) => text)]);
  clearCalls(s);
  ageRounds(s, 121);
  hook(s);
  assert.deepEqual(judgedTexts(s), messages.map(([, text]) => [text]), '又答坏了：三条各自单独判');
  const [x] = queue(s, 'claude').map(e => e.value);
  assert.equal(x.text, messages[1][1], '好的两条判完');
  for (const n of [4, 5]) {
    clearCalls(s);
    ageRounds(s, 241);
    hook(s);
    assert.deepEqual(judgedTexts(s), [[x.text]], `第 ${n} 轮`);
  }
  assert.deepEqual(queue(s, 'claude'), []);
  assert.deepEqual(delivered(s, 'claude').filter(l => l.item_id === x.item_id).map(l => [l.status, l.code]), [['dropped', 'judge_failed']]);
  assert.deepEqual(results(s), []);
  // 坏的那条出了队列：下一轮不再答坏，再下一轮只隔 30 分钟。
  clearCalls(s);
  transcript(s, 'claude', [...messages, ['assistant', '第 3 条']]);
  ageRounds(s, 241);
  hook(s);
  assert.deepEqual(rounds(s).at(-1).failed_batches, []);
  transcript(s, 'claude', [...messages, ['assistant', '第 3 条'], ['user', '第 4 条']]);
  ageRounds(s, 31);
  assert.deepEqual(pickGate(decide('SessionEnd')), { due: true, run: true, blocked: null, failures: 0 });
});

// 毒条目让判断那次调用本身失败，紧接着的探针成功，判断调用是通的，就和整批答坏一样算这一批没判成：
// 认不出是哪一条，先整批再判一次，再失败就各自单独判，单独判满 3 次按 null 落盘。不能让它那一批每轮排第一、每轮失败，
// 把同批的、排在后面的和等送出的都拖住。替身的报错回显毒条目的原文：原文里碰巧有「Overloaded」「quota」这类字样时，
// 报错看着像模型服务不可用，环境是不是坏了照样由探针定，不由报错的字样定。
for (const [label, poisonText, detail] of [['退出码 1', '这条毒条目每次都让判断调用失败', 'exit 1'],
  ['报错里回显的原文带 Overloaded', '这条毒条目每次都让判断调用失败，原文讲 Overloaded 报错怎么重试', 'busy'],
  ['报错里回显的原文带 quota.rs', '这条毒条目每次都让判断调用失败，原文改了 quota.rs', 'exit 1'],
  ['报错里回显的原文带 /login', '这条毒条目每次都让判断调用失败，原文说先跑 /login 再试', 'auth']]) test(`判断调用一直失败的毒条目（${label}）：探针成功就记到这一批头上；先整批再判一次，再失败就各自单独判；好的判完送出，毒条目单独判满 3 次按 null 落盘，间隔恢复 30 分钟`, t => {
  const s = sandbox(t);
  const decide = decideWith(s);
  world(s, { crash: ['毒条目'], decide: { 里程碑A: MILESTONE } });
  const messages = [['user', '里程碑A 已完成，请记一下'], ['assistant', poisonText], ['user', '第 2 条']];
  const texts = messages.map(([, text]) => text);
  transcript(s, 'claude', messages);
  hook(s, { event: 'Stop' });
  const textOf = new Map(queue(s, 'claude').map(e => [e.value.item_id, e.value.text]));
  const judgedEachRound = [];
  for (const minutes of [0, 61, 121, 241, 241]) {
    clearCalls(s);
    ageRounds(s, minutes);
    hook(s);
    judgedEachRound.push(judgedTexts(s));
  }
  assert.deepEqual(judgedEachRound, [[texts, [PROBE]], [texts, [PROBE]], [[texts[0]], [texts[1]], [PROBE], [texts[2]]],
    [[texts[1]], [PROBE]], [[texts[1]], [PROBE]]],
    '每次调用失败后紧接着一次探针；第一次整批失败认不出是哪一条，整批再判一次；再失败就各自单独判，好的两条判完，毒条目单独判到第 3 次');
  assert.deepEqual(queue(s, 'claude'), [], '5 轮之内全部出队');
  assert.deepEqual(results(s), []);
  assert.deepEqual(delivered(s, 'claude').map(l => [textOf.get(l.item_id), l.status, l.code]),
    [[texts[2], 'null', undefined], [texts[0], 'imported', undefined], [texts[1], 'dropped', 'judge_failed']]);
  assert.deepEqual(worldState(s).imports.map(row => row.item.value), [MILESTONE.value]);
  assert.deepEqual(rounds(s).map(r => [r.failure, r.failed_batches.map(f => [f.batch, f.detail, f.items.length])]),
    [[null, [[1, detail, 3]]], [null, [[1, detail, 3]]], [null, [[2, detail, 1]]], [null, [[1, detail, 1]]], [null, [[1, detail, 1]]]],
    '调用失败的那一批记进 failed_batches，不算这一轮失败');
  // 毒条目出了队列：下一轮没有失败的批，再下一轮只隔 30 分钟。
  transcript(s, 'claude', [...messages, ['assistant', '第 3 条']]);
  ageRounds(s, 241);
  hook(s);
  assert.deepEqual(rounds(s).at(-1).failed_batches, []);
  transcript(s, 'claude', [...messages, ['assistant', '第 3 条'], ['user', '第 4 条']]);
  ageRounds(s, 31);
  assert.deepEqual(pickGate(decide('SessionEnd')), { due: true, run: true, blocked: null, failures: 0 });
});

for (const [label, poison] of [['毒条目在第一批', 0], ['毒条目在最后一批', 30]]) {
  test(`判断调用失败的那一批不挡住同一轮别的批：${label}，别的批照常判，判完要记的照常送出`, t => {
    const s = sandbox(t);
    world(s, { crash: ['毒条目'], decide: { 里程碑A: MILESTONE } });
    // 一批最多 30 条候选：31 条装成 30 条和 1 条两批。要记的那条放在毒条目不在的那一批。
    const texts = Array.from({ length: 31 }, (_, n) => `第 ${n} 条`);
    texts[poison] = '这条毒条目每次都让判断调用失败';
    texts[30 - poison] = '里程碑A 已完成，请记一下';
    transcript(s, 'claude', texts.map(text => ['user', text]));
    hook(s);
    assert.deepEqual(rounds(s)[0].calls.map(c => c.kind), poison === 0 ? ['prepare', 'judge', 'probe', 'judge', 'send', 'report']
      : ['prepare', 'judge', 'judge', 'probe', 'send', 'report'], '调用失败的那一批之后紧接着一次探针');
    const made = calls(s);
    const probe = made.find(isProbe);
    const crashed = made[made.indexOf(probe) - 1];
    assert.equal(crashed.crashed, true);
    assert.deepEqual(probe.argv, crashed.argv, '探针的命令行和判断一样');
    assert.equal(withoutBatch(probe.stdin), withoutBatch(crashed.stdin), '探针的提示词和判断一样，只换了这一批');
    const failed = poison === 0 ? texts.slice(0, 30) : [texts[30]];
    assert.deepEqual(rounds(s)[0].failed_batches.map(f => [f.batch, f.detail, f.items.length]), [[poison === 0 ? 1 : 2, 'exit 1', failed.length]]);
    assert.deepEqual(worldState(s).imports.map(row => row.item.value), [MILESTONE.value], '要记的那条这一轮就送进 world');
    assert.deepEqual(queue(s, 'claude').map(e => e.value.text).sort(), [...failed].sort(), '只有调用失败的那一批留在队列');
  });
}

// 环境坏了、准备照常：例如 CLI 升级以后不认判断才用的参数（claude 的 --tools ""、--strict-mcp-config、--disable-slash-commands，
// codex 的 features.plugins=false），每一次判断调用都失败。这不是哪一条候选的问题，不能记到候选头上、按 judge_failed 落盘：
// 条目都留在队列，这几轮按失败退避，环境好了照常判。
for (const agent of ['claude', 'codex']) {
  test(`${agent}: 判断调用每次都失败、准备照常：5 轮之后好的条目一条都没落盘、都还在队列，间隔按失败退避`, t => {
    const s = sandbox(t);
    world(s, { fail: { judge: 'exit2' }, decide: { 里程碑A: MILESTONE } }, { selection: { selection_id: SELECTION[agent] } });
    transcript(s, agent, [['user', '里程碑A 已完成，请记一下'], ['assistant', '好的，记下了'], ['user', '第 2 条']]);
    hook(s, { agent, event: 'Stop' });
    const queued = queue(s, agent).map(e => e.name).sort();
    assert.equal(queued.length, 3);
    const gaps = [];
    for (const minutes of [0, 61, 121, 241, 241]) {
      ageRounds(s, minutes);
      hook(s, { agent });
      const last = rounds(s).at(-1);
      gaps.push((Date.parse(last.next_round_at) - Date.parse(last.started_at)) / 60000);
    }
    assert.deepEqual(delivered(s, agent), [], '一条都没落盘（没有 judge_failed）');
    assert.deepEqual(queue(s, agent).map(e => e.name).sort(), queued, '都还在队列');
    assert.deepEqual(results(s), [], 'judge_failures 一笔都不记');
    assert.deepEqual(worldState(s).imports, []);
    assert.deepEqual(rounds(s).map(r => [r.failure?.class, r.failed_batches.length]), Array(5).fill(['other', 0]), '每一轮都按失败停下');
    assert.deepEqual(gaps, [60, 120, 240, 240, 240], '间隔按失败退避');
  });
}

test('规则开着、会话里只有被挡下的：会话结束或静默满 30 分钟也起一轮，不准备、不判断，挡下的落地，回执照常', t => {
  for (const trigger of ['SessionEnd', 'quiet']) {
    const s = sandbox(t);
    screenOn(s);
    const decide = decideWith(s);
    transcript(s, 'claude', [['user', '第 0 条'], ['assistant', SHORT], ['user', '第 2 条']]);
    assert.deepEqual(pickDue(decide('Stop')), { due: false, reason: null, queued: 3, judgeable: 0 }, '会话还在说话，挡下的先不落地');
    assert.deepEqual(calls(s), []);
    if (trigger === 'quiet') ageQueue(s, 'claude', 31);
    const decision = decide(trigger === 'quiet' ? 'Stop' : 'SessionEnd');
    assert.deepEqual(pickDue(decision), { due: true, reason: trigger === 'quiet' ? 'waited' : 'session_end', queued: 3, judgeable: 0 }, trigger);
    assert.equal(decision.run, true, trigger);
    assert.deepEqual(calls(s).map(c => c.kind), ['report'], trigger);
    assert.deepEqual(delivered(s, 'claude').map(l => [l.status, l.by]).sort(), [['screened', 'rule:short'], ['screened', 'rule:user'], ['screened', 'rule:user']]);
    assert.deepEqual(queue(s, 'claude'), []);
    assert.deepEqual(pick(rounds(s)[0]), { agent: 'claude', format: FORMAT.claude, trigger: trigger === 'quiet' ? 'waited' : 'session_end',
      taken: 0, accepted: 0, nulls: 0, failure: null, backlog: 0, report: { status: 'reported' } });
    assert.equal(rounds(s)[0].screened, 3);
  }
});

test('没有 session、line 的旧队列条目各自算一个会话，立即可判', t => {
  const s = sandbox(t);
  conversation(s, 'claude');
  hook(s, { event: 'Stop' });
  const dir = join(s.home, 'queue', ...FORMAT.claude.split('/'));
  for (const name of readdirSync(dir)) {
    const { session, line, ...old } = JSON.parse(readFileSync(join(dir, name), 'utf8'));
    writeFileSync(join(dir, name), JSON.stringify(old));
  }
  ageQueue(s, 'claude', 31, e => e.text === '今天天气不错');
  const decisionFile = join(s.root, 'decision.json');
  hook(s, { event: 'Stop', env: { WORLD_CAPTURE_DECISION_FILE: decisionFile } });
  assert.deepEqual(pickDue(JSON.parse(readFileSync(decisionFile, 'utf8'))), { due: true, reason: 'waited', queued: 6, judgeable: 6 });
  const [, judge] = calls(s);
  assert.equal(judge.batch.sessions.length, 6, '一条一个会话');
  assert.ok(judge.batch.sessions.every(g => g.entries.length === 1 && g.entries[0].key));
  const lines = delivered(s, 'claude');
  assert.equal(lines.length, 6);
  assert.ok(lines.every(l => !('session' in l) && !('line' in l)), '旧条目没有这两项，delivered 里也不带');
});

test('Claude Code 的回执超过 50 KB：模型只看到「已存到文件」，回执照样从 tool_use_result 读出；存下的文件删掉', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE }, pad: 60000 });
  conversation(s, 'claude');
  hook(s);
  // 送出那次是 stream-json 输入：替身最后一口气写出 60 KB 多的事件流就退出。标准输出仍写文件，不经管道，所以一行不丢。
  assert.deepEqual(calls(s).find(c => c.kind === 'send').control, ['initialize', 'mcp_status']);
  const imported = delivered(s, 'claude').filter(l => l.status === 'imported');
  assert.equal(imported.length, 2);
  assert.deepEqual(imported.map(l => l.import_id).sort(), worldState(s).imports.map(row => row.import_id).sort());
  const projects = join(s.profile, '.claude', 'projects');
  assert.deepEqual(existsSync(projects) ? readdirSync(projects) : [], []);
});

test('projects 下本人自己留了东西的目录不删', t => {
  const s = sandbox(t);
  conversation(s, 'claude');
  const slug = join(s.home, 'work').replace(/[^A-Za-z0-9]/g, '-');
  mkdirSync(join(s.profile, '.claude', 'projects', slug, 'memory'), { recursive: true });
  writeFileSync(join(s.profile, '.claude', 'projects', slug, 'memory', 'note.md'), '本人自己的');
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report']);
  assert.equal(existsSync(join(s.profile, '.claude', 'projects', slug, 'memory', 'note.md')), true);
});

test('插件里只有钩子、包装与启动程序、它的源码、后台轮提示词和 0.1.7 的旧脚本；里面的 world 地址与 world 插件逐字一致', () => {
  const root = join(hooks, '..');
  assert.deepEqual(readdirSync(root).sort(), ['.claude-plugin', '.codex-plugin', 'README.md', 'bin', 'hooks', 'launcher', 'plugin.json']);
  assert.deepEqual(readdirSync(hooks).sort(), ['capture.jq', 'capture.ps1', 'capture.sh', 'claude.json', 'codex.json',
    'round-prompt.md', 'round.jq', 'setup.jq']);
  const bin = readdirSync(join(root, 'bin')).sort();
  assert.deepEqual(bin.filter(name => !/^capture-(darwin|windows)-(amd64|arm64)(\.exe)?$/.test(name)), ['run.ps1', 'run.sh']);
  const url = WORLD_URL.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  assert.match(readFileSync(join(root, 'launcher', 'round.go'), 'utf8'), new RegExp(`^const worldURL = "${url}"$`, 'm'));
  assert.match(readFileSync(join(hooks, 'capture.sh'), 'utf8'), new RegExp(`^WORLD_URL=${url}$`, 'm'));
  assert.match(readFileSync(join(hooks, 'capture.ps1'), 'utf8'), new RegExp(`^  \\$script:WorldUrl = '${url}'$`, 'm'));
});

// ---------- 每周复核（ADR-0025 决定四） ----------

// 每周从被规则挡下的和判成 null 的条目里各抽最多 30 条，按会话文件重读原文、带上前后文重判一次，看判断漏没漏。
// 挂在一轮的末尾、同一把锁里：准备成功、没失败、时间够，并且离上一次复核完成满 7 天才跑。分歧只记进本机 audits/，不写 world。
const AUDITED = item('【ac-1】复核认为该记的一条（合成）');
const DAY = 86400000;
const utcDate = (at = new Date()) => at.toISOString().slice(0, 10);
const usageSum = list => list.reduce((sum, u) => ({ input_tokens: sum.input_tokens + u.input_tokens,
  cached_input_tokens: sum.cached_input_tokens + u.cached_input_tokens, output_tokens: sum.output_tokens + u.output_tokens }),
{ input_tokens: 0, cached_input_tokens: 0, output_tokens: 0 });
const counts = (pool, sampled, extra = {}) => ({ pool, sampled, unreadable: 0, unanswered: 0, invalid: 0, failed: 0, ...extra });
// 准备那次读目标的 since；不复核的轮是这一轮要判的候选里最早的上报时刻往前 24 小时。
const sinceOf = prepare => prepare.tool_calls.find(call => call.name === 'world_app_sources_targets').args.since;
const isoSeconds = ms => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');
const dayBefore = candidates => isoSeconds(Math.min(...candidates.map(e => Date.parse(e.reported_at))) - DAY);
// 要复核的轮，since 放宽到复核窗口起点往前 24 小时（准备在复核之前，所以只会比文件里记的窗口起点早几秒）。
function widened(prepare, audit) {
  const gap = Date.parse(audit.window.from) - DAY - Date.parse(sinceOf(prepare));
  assert.ok(gap >= 0 && gap < 60000, `since ${sinceOf(prepare)}，窗口起点 ${audit.window.from}`);
}
// 状态目录下（不算会话文件，它们在 sessions/）有没有哪个文件里有这段原文。
function stored(s, text) {
  return readdirSync(s.home, { withFileTypes: true, recursive: true }).filter(entry => entry.isFile())
    .some(entry => readFileSync(join(entry.parentPath ?? entry.path, entry.name), 'utf8').includes(text));
}
// sessions/ 下另一个 Claude Code 会话文件：每条 [角色, 原文]，uuid 带上文件名，几个文件之间不撞；时刻同 transcript。
function sessionFile(s, name, messages) {
  const path = join(s.sessions, `${name}.jsonl`);
  const at = n => new Date(Date.parse('2026-11-17T01:00:00Z') + n * 60000).toISOString();
  writeFileSync(path, rows.lines(messages.map(([role, text], n) => role === 'user' ? rows.cu(`${name}-u${n}`, at(n), text)
    : rows.ca(`${name}-a${n}`, `${name}-m${n}`, at(n), text))));
  return path;
}

for (const agent of ['claude', 'codex']) {
  test(`${agent}: 没有过复核：一轮末尾各抽挡下的和判成 null 的重判一次；复核那次不带任何工具，分歧只记进 audits/，用量记 kind audit`, t => {
    const s = sandbox(t, { audited: false });
    screenOn(s);
    world(s, { decide: { 里程碑A: MILESTONE }, audit: { decide: { 该记: AUDITED } } }, { selection: { selection_id: SELECTION[agent] } });
    const other = `该记的另一件事：${'细节'.repeat(150)}`;
    transcript(s, agent, [['user', '里程碑A 已完成，请记一下'], ['assistant', LONG], ['user', '里程碑B 也做完了，该记'], ['assistant', SHORT],
      ['user', '再看看别的'], ['assistant', other], ['user', '好的']]);
    hook(s, { agent, event: 'Stop' });
    const queued = new Map(queue(s, agent).map(e => [e.value.text, e.value]));
    hook(s, { agent });
    const made = calls(s);
    assert.deepEqual(made.map(c => c.kind), ['prepare', 'judge', 'send', 'report', 'audit', 'audit'], JSON.stringify(rounds(s)));
    const [round] = rounds(s);
    const [screenedCall, nullCall] = made.slice(4);
    for (const c of [screenedCall, nullCall]) {
      assert.deepEqual(c.argv, made[1].argv, '复核的命令行和判断一样：不带 world，不放行任何工具');
      assert.deepEqual(c.tool_calls, []);
      assert.equal(c.env.WORLD_AUTO_EXTRACT_ROUND, round.round_id, '在同一轮里、同一把锁里');
      assert.equal(c.rules_present, true);
      assert.equal(c.time_zone, 'Asia/Singapore');
      assert.deepEqual(c.targets, worldState(s).targets, '目标（含 recorded）直接用这一轮准备读到的');
      assert.deepEqual(c.submitted, [{ target_ref: MILESTONE.target_ref, value: MILESTONE.value, occurred_at: MILESTONE.occurred_at }],
        '带上这一轮判断已交出的结论');
    }
    // 两类各自装批：挡下的一批，判成 null 的一批。前后文从会话文件重读，挡下的这一批里判过的两条也是前后文。
    const screenedTexts = ['里程碑A 已完成，请记一下', '里程碑B 也做完了，该记', SHORT, '再看看别的', '好的'];
    assert.deepEqual(entriesOf(screenedCall), [['1', screenedTexts[0]], [null, LONG], ['2', screenedTexts[1]], ['3', SHORT],
      ['4', screenedTexts[3]], [null, other], ['5', screenedTexts[4]]]);
    assert.deepEqual(entriesOf(nullCall), [[null, screenedTexts[1]], [null, SHORT], [null, screenedTexts[3]], ['1', other], [null, '好的']],
      '前后各 3 条');
    const files = audits(s, agent);
    assert.deepEqual(files.map(f => f.name), [utcDate()]);
    const audit = files[0].value;
    assert.match(audit.audit_id, /^\d{8}T\d{6}Z-[0-9a-f]{8}$/);
    assert.deepEqual([audit.round_id, audit.agent, audit.format], [round.round_id, agent, FORMAT[agent]]);
    assert.ok(round.started_at <= audit.started_at && audit.started_at <= audit.finished_at && audit.finished_at <= round.finished_at);
    assert.equal(Date.parse(audit.window.to) - Date.parse(audit.window.from), 7 * DAY);
    assert.deepEqual([audit.screened, audit.null], [counts(5, 5), counts(1, 1)]);
    const [x, y] = [queued.get(screenedTexts[1]), queued.get(other)];
    assert.deepEqual(audit.disagreements, [
      { kind: 'screened', item_id: x.item_id, item_version: x.item_version, session: x.session, line: x.line, by: 'rule:user', result: AUDITED },
      { kind: 'null', item_id: y.item_id, item_version: y.item_version, session: y.session, line: y.line, result: AUDITED }]);
    const auditCalls = round.calls.filter(c => c.kind === 'audit');
    assert.equal(auditCalls.length, 2);
    assert.ok(auditCalls.every(c => c.usage.input_tokens > 0 && c.visible_tools === (agent === 'claude' ? 0 : null)));
    assert.deepEqual(audit.usage, usageSum(auditCalls.map(c => c.usage)));
    assert.equal(round.usage.input_tokens, round.calls.reduce((sum, c) => sum + c.usage.input_tokens, 0), '这一轮的合计也算上复核');
    assert.equal(audit.partial, false);
    assert.deepEqual(audit.invalid, []);
    assert.deepEqual(round.audit, { file: `audits/${FORMAT[agent]}/${utcDate()}.json`, screened: audit.screened, null: audit.null,
      disagreements: 2, partial: false });
    // 复核只读：delivered/、队列、results/ 和替身 world 在复核开始时什么样，跑完还是什么样；分歧的条目没送、也没改记。
    assert.deepEqual(untouched(s.home, worldState(s)), screenedCall.untouched);
    assert.deepEqual(delivered(s, agent).filter(l => [x.item_id, y.item_id].includes(l.item_id)).map(l => l.status), ['screened', 'null']);
    assert.equal(worldState(s).imports.length, 1, 'world 里只有这一轮自己送的那条');
    assert.ok(!stored(s, screenedTexts[1]) && !stored(s, other), '原文只在内存里用，本机不另存');
    if (!windows) {
      assert.equal(statSync(auditDir(s, agent)).mode & 0o777, 0o700);
      assert.equal(statSync(join(auditDir(s, agent), `${utcDate()}.json`)).mode & 0o777, 0o600);
    }
  });
}

test('复核离上一次完成满 7 天才跑：看 audits/ 里最新的那份，不满不跑；满了在下一轮末尾跑，跑完又要再等 7 天', t => {
  const s = sandbox(t, { audited: false });
  audited(s, 'claude', new Date(Date.now() - 20 * DAY));
  const recent = new Date(Date.now() - 7 * DAY + 3600000);
  audited(s, 'claude', recent);
  const messages = [['user', '第 0 条'], ['assistant', '第 1 条']];
  // 会话时刻取两小时前：静默已满 30 分钟，候选的 since 又晚于复核窗口起点往前 24 小时，放宽才看得出来。
  // 写死成固定日期的话，日子一过 8 天 since 就被候选拉得更早，widened 必然失败（2026-11-24 起 CI 红过）。
  const start = new Date(Date.now() - 2 * 3600000).toISOString();
  transcript(s, 'claude', messages, start);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report'], '最新的那份 6 天 23 小时前做完：不跑（更早那份满了也不算）');
  assert.equal(rounds(s)[0].audit, null);
  rmSync(join(auditDir(s, 'claude'), `${utcDate(recent)}.json`));
  audited(s, 'claude', new Date(Date.now() - 7 * DAY - 60000));
  assert.equal(sinceOf(calls(s)[0]), dayBefore(judged(calls(s)[1])), '不复核的轮，since 照旧');
  for (const n of [2, 3]) {
    clearCalls(s);
    messages.push(['user', `第 ${n} 轮的问`], ['assistant', `第 ${n} 轮的答`]);
    transcript(s, 'claude', messages, start);
    ageRounds(s, 31);
    hook(s);
    const ran = n === 2;
    assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', ...(ran ? ['audit'] : [])], `第 ${n} 轮`);
    assert.equal(rounds(s).at(-1).audit === null, !ran, `第 ${n} 轮`);
    if (ran) widened(calls(s)[0], audits(s, 'claude').at(-1).value);
    else assert.equal(sinceOf(calls(s)[0]), dayBefore(judged(calls(s)[1])), `第 ${n} 轮不复核，since 照旧`);
  }
  assert.equal(audits(s, 'claude').length, 3);
  assert.deepEqual(audits(s, 'claude').at(-1).value.null, counts(4, 4));
});

test('要复核的轮，准备读 recorded 从复核窗口起点往前 24 小时起：3 天前已记进 world 的事实只带进复核的提示词，复核照它判 null，不算分歧；判断照旧只用原 since 以来的', t => {
  const s = sandbox(t);
  transcript(s, 'claude', [['user', '里程碑C 完成了'], ['assistant', '好的']]);
  hook(s, { event: 'Stop' });
  const x = queue(s, 'claude').map(e => e.value).find(e => e.text === '里程碑C 完成了');
  hook(s);
  // 这一条 3 天前判成 null；同一件事那时已经记进了 world。
  const file = join(s.home, 'delivered', ...FORMAT.claude.split('/')) + '.jsonl';
  const threeDaysAgo = isoSeconds(Date.now() - 3 * DAY);
  writeFileSync(file, delivered(s, 'claude').map(l => JSON.stringify(l.item_id === x.item_id ? { ...l, at: threeDaysAgo } : l) + '\n').join(''));
  const fact = { occurred_at: threeDaysAgo, source: 'event', text: '【ac-1】里程碑C 完成（实测）' };
  // 服务端交的 occurred_at 带毫秒。
  const recent = { occurred_at: new Date(Date.now() - 3600000).toISOString(), source: 'capture', text: '【ac-1】别的进展（实测）' };
  world(s, { audit: { decide: { 里程碑C: AUDITED } } }, { targets: [{ ...worldState(s).targets[0], recorded: [fact, recent] }] });
  rmSync(auditDir(s, 'claude'), { recursive: true });
  clearCalls(s);
  // 触发这一轮的是一条现在说的话：不放宽的话 since 只到一天前，3 天前的事实读不到。
  const today = join(s.sessions, 'today.jsonl');
  writeFileSync(today, rows.lines([rows.cu('today-u0', new Date().toISOString(), '今天的新消息')]));
  ageRounds(s, 31);
  hook(s, { transcript: today });
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit']);
  const [audit] = audits(s, 'claude').map(f => f.value);
  widened(calls(s)[0], audit);
  const call = calls(s).find(c => c.kind === 'audit');
  assert.deepEqual(call.targets[0].recorded, [fact, recent], '放宽后读到的 recorded 带进复核的提示词');
  assert.deepEqual(calls(s)[1].targets[0], { ...call.targets[0], recorded: [recent] },
    '这一轮的判断只用原 since（候选里最早的上报时刻往前 24 小时）以来的 recorded，别的照旧');
  assert.ok(judged(call).some(e => e.text === x.text));
  assert.deepEqual([audit.null.sampled, audit.disagreements], [3, []], '已记过的照 recorded 判 null，不算分歧');
});

test('准备失败的轮不复核，留给下一轮；下一轮准备成功了才跑', t => {
  const s = sandbox(t);
  const messages = [['user', '第 0 条'], ['assistant', '第 1 条']];
  transcript(s, 'claude', messages);
  hook(s);
  rmSync(auditDir(s, 'claude'), { recursive: true });
  const { targets } = worldState(s);
  world(s, {}, { targets: [] });
  clearCalls(s);
  transcript(s, 'claude', [...messages, ['user', '第 2 条']]);
  ageRounds(s, 31);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare']);
  assert.deepEqual([rounds(s).at(-1).failure, rounds(s).at(-1).audit], [{ class: 'other', detail: 'targets_empty' }, null]);
  assert.deepEqual(audits(s, 'claude'), []);
  world(s, {}, { targets });
  clearCalls(s);
  ageRounds(s, 61);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit']);
  assert.equal(audits(s, 'claude').length, 1);
});

test('复核只抽最近 7 天里挡下的和判成 null 的，每类随机抽最多 30 条；7 天前的、dropped 的、送进 world 的不抽', t => {
  const s = sandbox(t);
  screenOn(s);
  world(s, { decide: { 里程碑A: MILESTONE } });
  const messages = Array.from({ length: 45 }, (_, n) => [['user', `第 ${n} 问`],
    ['assistant', `第 ${n} 答：${n === 0 ? '里程碑A 完成了' : ''}${'细节'.repeat(150)}`]]).flat();
  transcript(s, 'claude', messages);
  hook(s, { event: 'Stop' });
  const textOf = new Map(queue(s, 'claude').map(e => [e.name, e.value.text]));
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'judge', 'send', 'report']);
  // 挡下的、判成 null 的各有 5 条改成 8 天前落进 delivered/；判成 null 的另有 3 条改成 dropped（judge_failed）。
  const file = join(s.home, 'delivered', ...FORMAT.claude.split('/')) + '.jsonl';
  const lines = delivered(s, 'claude');
  const old = new Date(Date.now() - 8 * DAY).toISOString().replace(/\.\d{3}Z$/, 'Z');
  const pick = (status, from, to) => lines.filter(l => l.status === status).slice(from, to).map(key);
  const [aged, dropped] = [[...pick('screened', 0, 5), ...pick('null', 0, 5)], pick('null', 5, 8)];
  writeFileSync(file, lines.map(l => JSON.stringify(aged.includes(key(l)) ? { ...l, at: old }
    : dropped.includes(key(l)) ? { ...l, status: 'dropped', code: 'judge_failed' } : l) + '\n').join(''));
  rmSync(auditDir(s, 'claude'), { recursive: true });
  clearCalls(s);
  transcript(s, 'claude', [...messages, ['user', '第 45 问'], ['assistant', `第 45 答：${'细节'.repeat(150)}`]]);
  hook(s, { event: 'Stop' });
  for (const e of queue(s, 'claude')) textOf.set(e.name, e.value.text);
  ageRounds(s, 31);
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit', 'audit']);
  const eligible = status => new Set(delivered(s, 'claude').filter(l => l.status === status && !aged.includes(key(l))).map(l => textOf.get(key(l))));
  const [screened, nulls] = [eligible('screened'), eligible('null')];
  assert.deepEqual([screened.size, nulls.size], [41, 37]);
  const [audit] = audits(s, 'claude').map(f => f.value);
  assert.deepEqual([audit.screened, audit.null], [counts(41, 30), counts(37, 30)]);
  const [first, second] = calls(s).filter(c => c.kind === 'audit').map(c => judged(c).map(e => e.text));
  for (const [label, picked, pool] of [['挡下的', first, screened], ['判成 null 的', second, nulls]]) {
    assert.equal(new Set(picked).size, 30, label);
    assert.ok(picked.every(text => pool.has(text)), `${label}只从最近 7 天的这一类里抽`);
  }
});

test('复核按会话文件重读原文、带上前后各 3 条：会话文件或位置文件没了、原文变了、旧行没有 session 的计 unreadable；规则关着时挡下的那类是 0 条', t => {
  const s = sandbox(t);
  world(s, { decide: { 里程碑A: MILESTONE } });
  const long = `里程碑A 的长前后文开头${'文'.repeat(1990)}结尾`;
  const round = (path, event = 'SessionEnd') => { ageRounds(s, 31); hook(s, { transcript: path, event }); };
  round(sessionFile(s, 'a', [['user', '里程碑A 第 0 条'], ['assistant', '里程碑A 第 1 条'], ['user', '里程碑A 第 2 条'],
    ['assistant', '要复核的这一条'], ['user', long], ['assistant', '里程碑A 第 5 条'], ['user', '里程碑A 第 6 条'], ['assistant', '里程碑A 第 7 条']]));
  const b = sessionFile(s, 'b', [['user', '会话 b 第 0 条'], ['assistant', '会话 b 第 1 条']]);
  round(b);
  const c = [['user', '会话 c 第 0 条'], ['assistant', '会话 c 第 1 条']];
  round(sessionFile(s, 'c', c));
  const f = sessionFile(s, 'f', [['user', '会话 f 第 0 条']]);
  round(f);
  // 一轮中间（Stop）读进来的答复，后来被同一轮更晚的答复顶掉：整份读不出它，只读到它那一行为止才找得回。同一个文件里有两条这样的。
  const e = [['user', '会话 e 的请求'], ['assistant', '会话 e 的中间答复']];
  round(sessionFile(s, 'e', e), 'Stop');
  e.push(['assistant', '会话 e 的第二个中间答复']);
  round(sessionFile(s, 'e', e), 'Stop');
  round(sessionFile(s, 'e', [...e, ['assistant', '会话 e 的最后答复']]));
  assert.equal(delivered(s, 'claude').filter(l => l.status === 'null').length, 10);
  rmSync(b);
  rmSync(join(s.home, 'transcripts', `${createHash('sha256').update(f).digest('hex')}.json`));
  sessionFile(s, 'c', [c[0], ['assistant', '会话 c 第 1 条（改过）']]);
  writeFileSync(join(s.home, 'delivered', ...FORMAT.claude.split('/')) + '.jsonl', JSON.stringify({ item_id: `entry-${'1'.repeat(64)}`,
    item_version: '2'.repeat(64), import_id: null, status: 'null', round_id: 'old', at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z') }) + '\n',
  { flag: 'a' });
  assert.deepEqual(contextFiles(s, 'claude'), [], '会话都结束了，前文存放已清掉');
  rmSync(auditDir(s, 'claude'), { recursive: true });
  clearCalls(s);
  round(sessionFile(s, 'd', [['user', '会话 d 第 0 条']]));
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit'], '规则关着：没有挡下的那一类');
  const [audit] = audits(s, 'claude').map(x => x.value);
  assert.deepEqual([audit.screened, audit.null], [counts(0, 0), counts(12, 7, { unreadable: 5 })],
    'b 的 2 条、f 的 1 条、c 改过的 1 条和旧行 1 条读不到');
  const [call] = calls(s).filter(x => x.kind === 'audit');
  assert.deepEqual(judged(call).map(x => x.text).sort(), ['要复核的这一条', '会话 c 第 0 条', '会话 e 的请求', '会话 e 的中间答复',
    '会话 e 的第二个中间答复', '会话 e 的最后答复', '会话 d 第 0 条'].sort());
  const group = text => call.batch.sessions.find(g => g.entries.some(x => x.text === text)).entries;
  assert.deepEqual(group('要复核的这一条').map(x => [x.key ?? null, x.text, x.truncated ?? null]), [[null, '里程碑A 第 0 条', null],
    [null, '里程碑A 第 1 条', null], [null, '里程碑A 第 2 条', null], [group('要复核的这一条')[3].key, '要复核的这一条', null],
    [null, `${long.slice(0, 1000)}\n[中间省略 ${long.length - 1500} 字]\n${long.slice(-500)}`, long.length], [null, '里程碑A 第 5 条', null],
    [null, '里程碑A 第 6 条', null]], '前后文从会话文件重读，前后各 3 条，长的只交头尾');
  assert.ok(group('要复核的这一条')[3].key);
  assert.deepEqual(group('会话 e 的中间答复').map(x => x.text), ['会话 e 的请求', '会话 e 的中间答复', '会话 e 的第二个中间答复',
    '会话 e 的最后答复']);
  assert.deepEqual(group('会话 c 第 0 条').map(x => [Boolean(x.key), x.text]), [[true, '会话 c 第 0 条'], [false, '会话 c 第 1 条（改过）']]);
});

for (const [label, scenario, extra] of [['回复解析不了', { audit: { unreadable: ['天气'] } }, { failed: 1 }],
  ['那次调用失败', { fail: { audit: 'network' } }, { failed: 1 }], ['漏了两条', { audit: { omit: ['天气'] } }, { unanswered: 2 }]]) {
  test(`复核那一批${label}：不重试，记进计数，复核照样写完，这一轮不算失败`, t => {
    const s = sandbox(t, { audited: false });
    world(s, scenario);
    conversation(s, 'claude');
    hook(s);
    assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit']);
    const [audit] = audits(s, 'claude').map(x => x.value);
    assert.deepEqual([audit.null, audit.disagreements], [counts(6, 6, extra), []]);
    assert.equal(rounds(s)[0].failure, null);
  });
}

test('复核交回的结果照判断那一步的规则核：合规、带时刻的非 null 才是分歧；不合规的只计 invalid、只记是哪条，不留交回的内容；没带时刻的按 null 算', t => {
  const s = sandbox(t, { audited: false });
  const huge = '抄'.repeat(5000);
  const { occurred_at: _, ...untimed } = AUDITED;
  world(s, { audit: { decide: { 请记一下: AUDITED, 聊聊天气: { ...AUDITED, value: huge }, 天气不错: {}, 版本号: untimed } } });
  conversation(s, 'claude');
  hook(s, { event: 'Stop' });
  const queued = new Map(queue(s, 'claude').map(e => [e.value.text, e.value]));
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report', 'audit']);
  const [audit] = audits(s, 'claude').map(f => f.value);
  assert.deepEqual(audit.null, counts(6, 6, { invalid: 2 }));
  const ref = text => { const e = queued.get(text); return { kind: 'null', item_id: e.item_id, item_version: e.item_version, session: e.session, line: e.line }; };
  assert.deepEqual(audit.disagreements, [{ ...ref('里程碑A 已完成，请记一下'), result: AUDITED }], '没带时刻的不算分歧');
  assert.deepEqual(audit.invalid, [ref('随便聊聊天气'), ref('今天天气不错')]);
  assert.equal(rounds(s)[0].audit.disagreements, 1);
  assert.ok(!stored(s, huge), '不合规的交回内容不落盘');
});

test('audits/ 写不了：复核一次都不调用，直接作罢，这一轮记 audits_unwritable', t => {
  const s = sandbox(t, { audited: false });
  writeFileSync(join(s.home, 'audits'), '');
  conversation(s, 'claude');
  hook(s);
  assert.deepEqual(calls(s).map(c => c.kind), ['prepare', 'judge', 'report']);
  const [round] = rounds(s);
  assert.deepEqual([round.failure, round.audit], [null, { failure: { class: 'other', detail: 'audits_unwritable' } }]);
});

test('复核到一半时间不够：已经判出的照样落进 audits/，记 partial；没起的批不算抽中', t => {
  const s = sandbox(t, { audited: false });
  screenOn(s);
  // 复核那几批照判断装批：每条候选截成 8000 字，一批最多 7 条，挡下的 30 条装 5 批。第一批照常答，后面的一直不答，各等满一次调用的时限。
  world(s, { audit: { decide: { 要记的: AUDITED }, hang: ['（慢）'] } });
  transcript(s, 'claude', Array.from({ length: 30 }, (_, n) => [['user', `第 ${n} 问${n === 0 ? '，要记的' : n >= 7 ? '（慢）' : ''}：${'问'.repeat(9000)}`],
    ['assistant', `第 ${n} 答（慢）：${'答'.repeat(9000)}`]]).flat());
  hook(s, { env: { WORLD_CAPTURE_ROUND_LIMIT: '20' } });
  const kinds = calls(s).map(c => c.kind);
  assert.deepEqual(kinds.slice(0, 7), ['prepare', 'judge', 'judge', 'judge', 'judge', 'judge', 'report']);
  const made = calls(s).filter(c => c.kind === 'audit');
  assert.ok(made.length >= 2 && made.length <= 5 && made.every(c => judged(c).length <= 7), JSON.stringify(rounds(s)[0].calls));
  const [audit] = audits(s, 'claude').map(f => f.value);
  assert.equal(audit.partial, true);
  assert.deepEqual(audit.screened, counts(30, made.reduce((n, c) => n + judged(c).length, 0), { failed: made.length - 1 }));
  assert.deepEqual(audit.null, counts(30, 0), '判成 null 的那类一批都没起');
  assert.deepEqual(audit.disagreements.map(d => [d.kind, d.result]), [['screened', AUDITED]]);
  const [round] = rounds(s);
  assert.equal(round.failure, null);
  assert.deepEqual(round.audit, { file: `audits/${FORMAT.claude}/${utcDate()}.json`, screened: audit.screened, null: audit.null,
    disagreements: 1, partial: true });
});

test('audits/ 每种格式最多留 26 份，最早的删掉', t => {
  const s = sandbox(t, { audited: false });
  for (let n = 30; n >= 1; n -= 1) audited(s, 'claude', new Date(Date.now() - n * 7 * DAY - 60000));
  conversation(s, 'claude');
  hook(s);
  const names = audits(s, 'claude').map(f => f.name);
  assert.equal(names.length, 26);
  assert.equal(names.at(-1), utcDate());
  assert.equal(names[0], utcDate(new Date(Date.now() - 25 * 7 * DAY - 60000)));
  assert.equal(audits(s, 'codex').length, 0, '两种格式各算各的');
});
