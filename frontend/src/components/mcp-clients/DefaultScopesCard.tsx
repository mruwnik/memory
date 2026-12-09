import { useState } from 'react'
import type { SettingRow } from '@/hooks/useSettings'
import { SourceBadge, lockedNote, useSettingsState, type Save } from '@/components/settings/SettingsPage'
import { Button, Card, Field, FormActions, MultiSelect, Notice } from '@/components/shared/ui'

const CLIENT_SCOPES_KEY = 'mcp_client_default_scopes'

const DefaultScopesForm = ({ row, busy, save }: { row: SettingRow; busy: boolean; save: Save }) => {
  const current = Array.isArray(row.value) ? row.value as string[] : []
  const [picked, setPicked] = useState(current)
  if (row.locked) {
    return <p className="text-sm text-slate-700">{current.join(', ') || 'none'}. {lockedNote(row)}.</p>
  }
  return (
    <form className="space-y-3" onSubmit={e => { e.preventDefault(); void save({ [row.key]: picked }, 'Default MCP client scopes saved.') }}>
      {row.error && <Notice tone="warning">{row.error}</Notice>}
      <Field label="Default scopes">
        <MultiSelect options={row.choices} value={picked} onChange={setPicked} placeholder="No access" />
      </Field>
      <FormActions>
        {row.source === 'ui' && <Button disabled={busy} onClick={async () => { if (await save({ [row.key]: null }, 'Default MCP client scopes reset.')) setPicked(['read']) }}>Reset</Button>}
        <Button type="submit" variant="primary" disabled={busy}>Save defaults</Button>
      </FormActions>
    </form>
  )
}

/** Admins only: reads and writes the instance settings. */
export const DefaultScopesCard = () => {
  const { state, loadError, notice, save, busy } = useSettingsState()
  const row = state?.settings.find(s => s.key === CLIENT_SCOPES_KEY)
  if (!row && !loadError) return null
  return (
    <Card region title="Default for new clients" actions={row && <SourceBadge row={row} />}
      description="Scopes a newly connected MCP client gets. Its user can then widen it, up to their own scopes, below. Clients already connected keep theirs; the web UI always has full access.">
      {loadError && <Notice tone="error">{loadError}</Notice>}
      {notice}
      {row && <DefaultScopesForm row={row} busy={busy} save={save} />}
    </Card>
  )
}
