import React, { useCallback, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'

let token = ''                         // memory only: closing or reloading the tab signs out
async function api(path, body, method) {
  const form = body instanceof FormData
  const r = await fetch('/api' + path, { method: method || (body ? 'POST' : 'GET'),
    headers: { ...(token && { Authorization: 'Bearer ' + token }), ...(body && !form && { 'Content-Type': 'application/json' }) },
    body: body && (form ? body : JSON.stringify(body)) })
  if (r.status === 204) return null
  const d = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Check the form and try again.')
  return d
}
function useAction() {
  const [busy, setBusy] = useState(false), [error, setError] = useState('')
  const run = async f => { setBusy(true); setError(''); try { return await f() } catch (e) { setError(e.message) } finally { setBusy(false) } }
  return [busy, error && <p className="bad" role="alert">{error}</p>, run]
}
const fields = e => Object.fromEntries(new FormData(e.currentTarget))

function Login({ done }) {
  const [busy, error, run] = useAction()
  return <form className="login" onSubmit={e => { e.preventDefault(); const f = fields(e); run(async () => { token = (await api('/login', f)).token; done(await api('/me')) }) }}>
    <h1>Sign in</h1>
    <label>Organisation<input name="org" required autoFocus /></label><label>Email<input name="email" type="email" required autoComplete="username" /></label>
    <label>Password<input name="password" type="password" required autoComplete="current-password" /></label>{error}
    <button className="main" disabled={busy}>Sign in</button></form>
}
function Ask() {
  const [busy, error, run] = useAction(), [turns, setTurns] = useState([])
  return <><form onSubmit={e => { e.preventDefault(); const form = e.currentTarget, f = fields(e); run(async () => {
      const history = turns.slice(0, 2).reverse().flatMap(t => [t.q, t.answer.slice(0, 1500)])
      const a = await api(f.kind, { question: f.question, ...(f.kind === '/ask' && { history }) }); setTurns([{ q: f.question, ...a }, ...turns]); form.reset() }) }}>
    <label>Question<textarea name="question" rows="3" required maxLength="2000" /></label>
    <div className="row"><label>Method<select name="kind"><option value="/ask">Direct answer</option><option value="/research">Multi-step research</option></select></label><button className="main" disabled={busy}>{busy ? 'Answering…' : 'Ask'}</button></div>{error}</form>
    {turns.map((t, i) => <article className="answer" key={turns.length - i}><b>{t.q}</b>{'\n\n'}{t.answer}
      {t.citations.map(c => <blockquote key={c.n}>[{c.n}] {c.title}{c.excerpt && <><br />{c.excerpt}{c.excerpt.length >= 240 && '…'}</>}</blockquote>)}
      {t.grounded === false && <p className="mut">No source supports an answer, so treat this as unanswered.</p>}
      {t.latency_ms && <p className="mut">{(t.latency_ms / 1000).toFixed(1)} s, {t.tokens.prompt + t.tokens.completion} tokens</p>}</article>)}</>
}
function Documents({ me }) {
  const [docs, setDocs] = useState(), [out, setOut] = useState(), [busy, error, run] = useAction(), edit = me.role !== 'viewer'
  const load = useCallback(() => run(async () => setDocs(await api('/documents'))), [])
  useEffect(() => { load() }, [load])
  return <>{edit && <form onSubmit={e => { e.preventDefault(); const form = e.currentTarget, d = new FormData(form); run(async () => { await api('/documents', d); form.reset(); setDocs(await api('/documents')) }) }}>
      <div className="row"><label>File<input type="file" name="file" required accept=".pdf,.docx,.txt,.md,.html,.htm,.csv" /></label><label>Title<input name="title" placeholder="Uses the file name" /></label>
      <label>Visible to<select name="visibility"><option value="tenant">Everyone in the organisation</option><option value="restricted">Only me and people I share with</option></select></label><button className="main" disabled={busy}>Upload</button></div></form>}
    {error}{out && <div className="answer"><b>{out.title}</b>{'\n\n'}{out.text}</div>}
    {docs && !docs.length && <p className="mut">No documents yet.{edit && ' Upload one to start asking questions.'}</p>}
    {docs?.length > 0 && <div className="scroll"><table><thead><tr><th>Title</th><th>Version</th><th>Access</th><th /></tr></thead><tbody>{docs.map(d => <tr key={d.id}><td>{d.title}</td><td>{d.current_version}</td><td>{d.visibility === 'tenant' ? 'Organisation' : 'Restricted'}</td><td><button disabled={busy} onClick={() => run(async () => setOut({ title: d.title, text: (await api(`/documents/${d.id}/summarize`, {})).summary }))}>Summarise</button>{' '}
      {(me.role === 'admin' || d.owner_id === me.user_id) && edit && <button disabled={busy} onClick={() => confirm(`Delete "${d.title}"? This cannot be undone.`) && run(async () => { await api(`/documents/${d.id}`, null, 'DELETE'); setDocs(await api('/documents')) })}>Delete</button>}</td></tr>)}</tbody></table></div>}</>
}
function Admin() {
  const [users, setUsers] = useState([]), [log, setLog] = useState([]), [busy, error, run] = useAction()
  const load = async () => { setUsers(await api('/users')); setLog(await api('/audit?limit=50')) }
  useEffect(() => { run(load) }, [])
  return <><h2>Users</h2><form onSubmit={e => { e.preventDefault(); const form = e.currentTarget, f = fields(e); run(async () => { await api('/users', f); form.reset(); await load() }) }}><div className="row"><label>Email<input name="email" type="email" required /></label><label>Password<input name="password" type="password" minLength="12" required autoComplete="new-password" /></label><label>Role<select name="role"><option>viewer</option><option>editor</option><option>admin</option></select></label><button className="main" disabled={busy}>Add user</button></div></form>{error}
    <div className="scroll"><table><tbody>{users.map(u => <tr key={u.id}><td>{u.email}</td><td>{u.role}</td><td>{u.active ? 'Active' : 'Deactivated'}</td></tr>)}</tbody></table></div>
    <h2>Audit log</h2><div className="scroll"><table><tbody>{log.map((l, i) => <tr key={i}><td className="mut">{new Date(l.at).toLocaleString()}</td><td>{l.action}</td><td className="mut">{users.find(u => u.id === l.user_id)?.email}</td></tr>)}</tbody></table></div></>
}
function App() {
  const [me, setMe] = useState(), [tab, setTab] = useState('Ask')
  if (!me) return <Login done={setMe} />
  const tabs = { Ask: <Ask />, Documents: <Documents me={me} />, ...(me.role === 'admin' && { Admin: <Admin /> }) }
  return <><header><b>{me.tenant.name}</b><nav>{Object.keys(tabs).map(t => <button key={t} aria-current={t === tab ? 'page' : undefined} onClick={() => setTab(t)}>{t}</button>)}</nav><button onClick={() => { token = ''; setMe() }}>Sign out</button></header><main>{tabs[tab]}</main></>
}
createRoot(document.getElementById('root')).render(<App />)
