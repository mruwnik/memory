import { useCallback, useEffect, useState } from 'react'
import { useMcpClients, type GrantableScope, type McpClient } from '@/hooks/useMcpClients'
import { useAuth } from '@/hooks/useAuth'
import { DefaultScopesCard } from './DefaultScopesCard'
import { Badge, Button, Checkbox, ConfirmButton, EmptyState, Fieldset, FormActions, List, Modal, Page, RefreshButton, Row, Toolbar, useActionNotice } from '@/components/shared/ui'

const FULL_ACCESS = '*'

const CATEGORY_TITLES: Record<string, string> = {
  special: 'Everything',
  core: 'Knowledge base',
  integrations: 'Integrations',
  research: 'Research',
  organization: 'Organisation and planning',
  ai: 'AI',
}

const when = (iso: string | null) => iso && new Date(iso).toLocaleString()

const hostOf = (uri: string) => {
  try { return new URL(uri).host } catch { return uri }
}

const grantSummary = (granted: string[]) =>
  granted.includes(FULL_ACCESS) ? 'Full access: everything its user can do'
    : granted.length ? `Scopes: ${granted.join(', ')}` : 'No access'

export const McpClientsPage = () => {
  const { list, scopes, setScopes, remove } = useMcpClients()
  const { hasScope } = useAuth()
  const admin = hasScope(FULL_ACCESS)
  const [clients, setClients] = useState<McpClient[] | null>(null)
  const [grantable, setGrantable] = useState<GrantableScope[]>([])
  const [error, setError] = useState<string | null>(null)
  const [editing, setEditing] = useState<McpClient | null>(null)
  const { run, notice } = useActionNotice({ floating: true })

  const load = useCallback(async () => {
    try {
      const [found, offered] = await Promise.all([list(), scopes()])
      setClients(found)
      setGrantable(offered)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Unable to load MCP clients')
    }
  }, [list, scopes])
  useEffect(() => { void load() }, [load])

  return (
    <Page title="MCP clients" loading={clients === null && !error && 'Loading MCP clients...'} error={error} onRetry={load}
      description={`Apps connected to memory over OAuth, such as Claude or an IDE. Each acts with at most the scopes granted here, and never more than ${admin ? 'its user' : 'you'} can.`}>
      {admin && <DefaultScopesCard />}
      <Toolbar actions={<RefreshButton onClick={load} />} />
      {notice}
      {clients?.length === 0 && <EmptyState message="No MCP clients have connected yet" />}
      {!!clients?.length && (
        <List>
          {clients.map(client => (
            <Row key={client.client_id} title={client.name || client.client_id}
              badges={<>
                {client.web_ui && <Badge tone="info">web UI</Badge>}
                {client.granted_scopes.includes(FULL_ACCESS) && <Badge tone="warning">full access</Badge>}
              </>}
              meta={[
                client.redirect_uris.map(hostOf).join(', '),
                `Registered ${when(client.created_at)}`,
                client.last_token_at ? `Last signed in or refreshed ${when(client.last_token_at)}` : 'Never signed in',
                admin && (client.users.length ? `Used by ${client.users.map(u => u.email).join(', ')}` : 'No users'),
              ]}
              actions={<>
                {!client.web_ui && <Button size="sm" onClick={() => setEditing(client)}>Edit scopes</Button>}
                {/* Anyone can register a client shaped like the web UI's; only an admin removes one. */}
                {(!client.web_ui || (admin && !client.current)) && (
                  <ConfirmButton
                    confirm={`Delete ${client.name || 'this client'}? Its tokens stop working at once; ${client.web_ui ? 'a browser using it must clear its storage for this site to sign in again' : 'it can connect again and will get the default scopes'}.`}
                    onConfirm={() => run(async () => { await remove(client.client_id); await load() }, 'Client deleted.')}>
                    Delete
                  </ConfirmButton>
                )}
              </>}>
              <p className="text-sm text-slate-600">{grantSummary(client.granted_scopes)}</p>
            </Row>
          ))}
        </List>
      )}
      {editing && (
        <ScopeEditor client={editing} grantable={grantable} onClose={() => setEditing(null)}
          onSave={async granted => { await setScopes(editing.client_id, granted); setEditing(null); await load() }} />
      )}
    </Page>
  )
}

interface ScopeEditorProps {
  client: McpClient
  grantable: GrantableScope[]
  onClose: () => void
  onSave: (granted: string[]) => Promise<void>
}

const ScopeEditor = ({ client, grantable, onClose, onSave }: ScopeEditorProps) => {
  const offered = new Set(grantable.map(s => s.value))
  const categories = [...new Set(grantable.map(s => s.category))]
  // Full access the editor can't grant as such still covers every scope they can.
  const [picked, setPicked] = useState(() => new Set(
    client.granted_scopes.includes(FULL_ACCESS) && !offered.has(FULL_ACCESS) ? offered : client.granted_scopes.filter(s => offered.has(s)),
  ))
  const [busy, setBusy] = useState(false)
  const { run, notice } = useActionNotice()
  const toggle = (scope: string) => setPicked(prev => {
    const next = new Set(prev)
    if (!next.delete(scope)) next.add(scope)
    return next
  })
  const submit = async () => {
    setBusy(true)
    await run(() => onSave([...picked].sort()))
    setBusy(false)
  }
  return (
    <Modal title={`Scopes for ${client.name || client.client_id}`} onClose={onClose}>
      <form className="space-y-4" onSubmit={e => { e.preventDefault(); void submit() }}>
        {notice}
        <p className="text-sm text-slate-600">Only scopes you hold are offered. A change applies to the client's next request.</p>
        {categories.map(category => (
          <Fieldset key={category} legend={CATEGORY_TITLES[category] ?? category}>
            {grantable.filter(s => s.category === category).map(scope => (
              <Checkbox key={scope.value} className="w-full"
                label={<span><span className="font-medium">{scope.label}</span> <span className="text-slate-600">{scope.description}</span></span>}
                checked={picked.has(scope.value)} onChange={() => toggle(scope.value)} />
            ))}
          </Fieldset>
        ))}
        <FormActions>
          <Button onClick={onClose}>Cancel</Button>
          <Button type="submit" variant="primary" disabled={busy}>{busy ? 'Saving...' : 'Save scopes'}</Button>
        </FormActions>
      </form>
    </Modal>
  )
}

