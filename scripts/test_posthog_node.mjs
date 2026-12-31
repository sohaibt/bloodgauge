#!/usr/bin/env node
// Runs the real posthog-node package against a live Bloodgauge server and checks what is saved.
// Needs Node 22.22 or later. From the repo folder:
//   npm install --no-save --ignore-scripts posthog-node@6.15.0
//   node scripts/test_posthog_node.mjs ./build/bloodgauge
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { PostHog } from 'posthog-node'

const BIN = process.argv[2] ?? './build/bloodgauge'
const PORT = 18961
const HOST = `http://127.0.0.1:${PORT}`
const TOKEN = 'test-admin-token-42'
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

const dir = mkdtempSync(join(tmpdir(), 'bg-sdk-'))
const server = spawn(BIN, ['serve', '--host', '127.0.0.1', '--port', String(PORT), '--db', join(dir, 'sdk.db')], {
  env: { ...process.env, BLOODGAUGE_ADMIN_TOKEN: TOKEN },
  stdio: 'ignore',
})

async function admin(method, path, body) {
  const r = await fetch(HOST + path, {
    method,
    headers: { Authorization: `Bearer ${TOKEN}` },
    body: body && JSON.stringify(body),
  })
  assert.equal(r.status, 200, `${method} ${path}`)
  return r.json()
}
const events = (name) => admin('GET', `/api/v1/events?limit=500&event_name=${encodeURIComponent(name)}`)
const setFlag = (flag) => admin('POST', '/api/v1/flags', flag)
async function personProps(id) {
  const people = await admin('GET', '/api/v1/persons?limit=500')
  return JSON.parse(people.find((p) => p.distinct_ids.includes(id)).props_json)
}

async function checkEvents(client) {
  const timestamp = new Date(Date.now() - 3_600_000)
  const uuid = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
  const properties = { price: 12.5, nested: { list: [1, 'é', '日本'] } }
  for (let i = 0; i < 2; i++) {
    client.capture({ distinctId: 'u1', event: 'order paid', uuid, timestamp, properties })
    await client.flush()
  }
  const saved = await events('order paid')
  assert.equal(saved.length, 1, 'the same uuid is saved one time')
  assert.equal(saved[0].distinct_id, 'u1')
  assert.equal(saved[0].ts_ms, timestamp.getTime())
  const props = JSON.parse(saved[0].props_json)
  assert.equal(props.price, 12.5)
  assert.deepEqual(props.nested, properties.nested)

  for (let i = 0; i < 400; i++) client.capture({ distinctId: `b${i % 50}`, event: 'bulk', properties: { i } })
  await client.flush()
  const numbers = new Set((await events('bulk')).map((e) => JSON.parse(e.props_json).i))
  assert.equal(numbers.size, 400, 'every event of a large send is saved')
}

async function checkIdentify(client) {
  client.identify({ distinctId: 'u2', properties: { email: 'a@example.com', plan: 'free' } })
  await client.flush()
  client.identify({ distinctId: 'u2', properties: { $set: { plan: 'pro' }, $set_once: { plan: 'x', source: 'ad' } } })
  await client.flush()
  const props = await personProps('u2')
  assert.deepEqual([props.email, props.plan, props.source], ['a@example.com', 'pro', 'ad'])

  client.capture({ distinctId: 'anon-9', event: 'before login' })
  await client.flush()
  client.capture({ distinctId: 'u9', event: '$identify', properties: { $anon_distinct_id: 'anon-9' } })
  client.capture({ distinctId: 'u9', event: 'after login' })
  await client.flush()
  const [before] = await events('before login')
  const [after] = await events('after login')
  assert.equal(before.person_id, after.person_id, 'the anonymous user is joined')
}

async function checkFlags(client) {
  await setFlag({ flag_key: 'on', enabled: true, rollout_pct: 100, payload_json: '{"color":"red"}' })
  await setFlag({ flag_key: 'off', enabled: false, rollout_pct: 100 })
  await setFlag({ flag_key: 'half', enabled: true, rollout_pct: 50 })
  await setFlag({
    flag_key: 'pro-only',
    enabled: true,
    rollout_pct: 100,
    filters_json: JSON.stringify([{ key: 'plan', op: 'equals', value: 'pro' }]),
  })
  const flags = await client.evaluateFlags('u1')
  assert.equal(flags.isEnabled('on'), true)
  assert.equal(flags.isEnabled('off'), false)
  assert.deepEqual(flags.getFlagPayload('on'), { color: 'red' })

  const pro = async (id, personProperties) => (await client.evaluateFlags(id, { personProperties })).isEnabled('pro-only')
  assert.equal(await pro('u1', { plan: 'pro' }), true)
  assert.equal(await pro('u1', { plan: 'free' }), false)
  assert.equal(await pro('u2'), true, 'uses the plan saved by identify')

  let on = 0
  for (let i = 0; i < 400; i++) {
    const first = (await client.evaluateFlags(`r${i}`)).isEnabled('half')
    if (i < 20) assert.equal((await client.evaluateFlags(`r${i}`)).isEnabled('half'), first, 'stable for one user')
    on += first ? 1 : 0
  }
  assert.ok(on > 140 && on < 260, `a 50% flag was on for ${on} of 400 users`)
}

async function checkWrongKey() {
  const client = new PostHog('phc_wrong', { host: HOST, captureMaxRetries: 0 })
  client.on('error', () => {})
  client.capture({ distinctId: 'u1', event: 'wrong key' })
  await client.flush().catch(() => {})
  assert.equal((await events('wrong key')).length, 0)
  await client.shutdown().catch(() => {})
}

let failed = false
try {
  for (let i = 0; i < 100; i++) {
    if (await fetch(`${HOST}/health`).then((r) => r.ok, () => false)) break
    await sleep(50)
  }
  const key = (await admin('GET', '/api/v1/project')).public_key
  const client = new PostHog(key, { host: HOST })
  const errors = []
  client.on('error', (e) => errors.push(String(e)))
  for (const check of [checkEvents, checkIdentify, checkFlags, checkWrongKey]) {
    await check(client)
    console.log(`ok    ${check.name}`)
  }
  await client.shutdown()
  assert.deepEqual(errors, [])
  console.log('POSTHOG-NODE: ALL CHECKS PASSED')
} catch (e) {
  failed = true
  console.error(e)
} finally {
  server.kill('SIGTERM')
  await new Promise((r) => (server.exitCode === null ? server.once('exit', r) : r()))
  rmSync(dir, { recursive: true, force: true })
}
process.exit(failed ? 1 : 0)
