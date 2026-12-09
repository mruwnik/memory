import { useState, useEffect, useCallback } from 'react'
import { Link } from 'react-router-dom'
import { useSources, EmailAccount, LLMKeyChoice, GoogleAccount, ImapFolder, EmailAccountTestResult } from '@/hooks/useSources'
import { Project } from '@/hooks/useProjects'
import { ProjectField, SensitivitySelect, SourceRow, SyncScheduleFields, TagsInput, TestConnectionButton, numberValue, useSourceProjects } from '../shared'
import { Button, Checkbox, EmptyState, ErrorState, Field, FieldRow, FormActions, Hint, Input, List, LoadingState, Modal, Notice, Section, Select, useActionNotice, Fieldset } from '@/components/shared/ui'
import { useSourcesContext } from '../context'
import { LLMKeyField, llmKeyLabel } from '../LLMKeyField'

export const EmailPanel = () => {
  const { listEmailAccounts, createEmailAccount, updateEmailAccount, deleteEmailAccount, syncEmailAccount, testEmailAccount, listGoogleAccounts } = useSources()
  const listProjects = useSourceProjects()
  const { userId, refreshCounts } = useSourcesContext()
  const [accounts, setAccounts] = useState<EmailAccount[]>([])
  const [googleAccounts, setGoogleAccounts] = useState<GoogleAccount[]>([])
  const [projects, setProjects] = useState<Project[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [showForm, setShowForm] = useState(false)
  const [editingAccount, setEditingAccount] = useState<EmailAccount | null>(null)
  const { run, notice } = useActionNotice({ floating: true })

  const loadAccounts = useCallback(async () => {
    try {
      const [emailData, googleData, projectData] = await Promise.all([
        listEmailAccounts(userId),
        listGoogleAccounts(userId),
        listProjects()
      ])
      setAccounts(emailData)
      setGoogleAccounts(googleData)
      setProjects(projectData)
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load accounts')
    } finally {
      setLoading(false)
      refreshCounts()
    }
  }, [listEmailAccounts, listGoogleAccounts, listProjects, userId, refreshCounts])

  // Reload when userId changes (admin switching user view)
  useEffect(() => { loadAccounts() }, [loadAccounts])

  const handleCreate = async (data: any) => {
    await createEmailAccount(data)
    setShowForm(false)
    loadAccounts()
  }

  const handleUpdate = async (data: any) => {
    if (editingAccount) {
      await updateEmailAccount(editingAccount.id, data)
      setEditingAccount(null)
      loadAccounts()
    }
  }

  const handleDelete = (id: number) => run(async () => {
    await deleteEmailAccount(id)
    loadAccounts()
  })

  const handleToggleActive = (account: EmailAccount) => run(async () => {
    await updateEmailAccount(account.id, { active: !account.active })
    loadAccounts()
  })

  const handleToggleSend = (account: EmailAccount) => run(async () => {
    await updateEmailAccount(account.id, { send_enabled: !account.send_enabled })
    loadAccounts()
  })

  const handleSync = (id: number) => run(async () => {
    await syncEmailAccount(id)
    loadAccounts()
  }, 'Sync queued')

  if (loading) return <LoadingState />
  if (error) return <ErrorState message={error} onRetry={loadAccounts} />

  return (
    <Section title="Email accounts" actions={<Button variant="primary" onClick={() => setShowForm(true)}>Add account</Button>}>
      {notice}
      {accounts.length === 0 ? (
        <EmptyState
          message="No email accounts configured"
          actionLabel="Add email account"
          onAction={() => setShowForm(true)}
        />
      ) : (
        <List>
          {accounts.map(account => (
            <SourceRow
              key={account.id}
              title={account.name}
              subtitle={account.email_address}
              deleteConsequence="The mail collected from it is deleted too."
              active={account.active}
              lastSyncAt={account.last_sync_at}
              sync={account}
              meta={[
                account.account_type === 'gmail' ? 'Gmail (OAuth)' : `${account.imap_server}:${account.imap_port}`,
                !!account.folders?.length && `Folders: ${account.folders.join(', ')}`,
                `LLM: ${llmKeyLabel(account.llm_key)}`,
              ]}
              onToggleActive={() => handleToggleActive(account)}
              additionalActions={
                <Button size="sm" aria-pressed={account.send_enabled} title="Allow email to be sent from this account: notifications, password resets and the email_send tool"
                  onClick={() => handleToggleSend(account)}>
                  {account.send_enabled ? 'Sending on' : 'Sending off'}
                </Button>
              }
              onEdit={() => setEditingAccount(account)}
              onDelete={() => handleDelete(account.id)}
              onSync={() => handleSync(account.id)}
            >
              {account.account_type !== 'gmail' && (
                <TestConnectionButton onTest={() => testEmailAccount({ id: account.id })} />
              )}
            </SourceRow>
          ))}
        </List>
      )}

      {showForm && (
        <EmailForm
          googleAccounts={googleAccounts}
          projects={projects}
          onSubmit={handleCreate}
          onCancel={() => setShowForm(false)}
        />
      )}

      {editingAccount && (
        <EmailForm
          account={editingAccount}
          googleAccounts={googleAccounts}
          projects={projects}
          onSubmit={handleUpdate}
          onCancel={() => setEditingAccount(null)}
        />
      )}
    </Section>
  )
}

// Sent-folder names to fall back on when a server doesn't advertise the
// \Sent SPECIAL-USE flag (older Dovecot, Courier, many self-hosted setups).
const SENT_FOLDER_NAMES = new Set(['sent', 'sent items', 'sent mail'])

// A folder is a sensible default to sync if it's the inbox or the Sent mailbox.
// The \Sent SPECIAL-USE flag is the primary signal; a name match is the
// fallback for flag-less servers.
const isDefaultSyncFolder = (folder: ImapFolder): boolean =>
  folder.selectable &&
  (folder.name.toUpperCase() === 'INBOX' ||
    folder.flags.includes('\\Sent') ||
    SENT_FOLDER_NAMES.has(folder.name.toLowerCase()))

export const defaultSyncFolders = (folders: ImapFolder[]): string[] =>
  folders.filter(isDefaultSyncFolder).map(f => f.name)

interface FolderPickerProps {
  folders: ImapFolder[]
  selected: string[]
  onChange: (selected: string[]) => void
  emptyHint: string
}

const FolderPicker = ({ folders, selected, onChange, emptyHint }: FolderPickerProps) => {
  const toggle = (name: string) =>
    onChange(
      selected.includes(name)
        ? selected.filter(n => n !== name)
        : [...selected, name],
    )
  // Saved folders stay listed so they can be unticked, even before or without the server's list.
  const unlisted = selected.filter(name => !folders.some(f => f.name === name))

  return (
    <Fieldset legend="Folders to sync">
      <Hint>{emptyHint}</Hint>
      <div className="max-h-48 overflow-y-auto border border-slate-200 rounded p-2 flex flex-col gap-1">
        {folders.map(folder => (
          <Checkbox key={folder.name}
            checked={selected.includes(folder.name)} disabled={!folder.selectable} onChange={() => toggle(folder.name)}
            label={<>{folder.name}{!folder.selectable && <span className="text-xs italic">(not selectable)</span>}</>} />
        ))}
        {unlisted.map(name => (
          <Checkbox key={name} checked onChange={() => toggle(name)}
            label={<>{name}{folders.length > 0 && <span className="text-xs italic"> (not found on the server)</span>}</>} />
        ))}
      </div>
    </Fieldset>
  )
}

interface EmailFormProps {
  account?: EmailAccount
  googleAccounts: GoogleAccount[]
  projects: Project[]
  onSubmit: (data: any) => Promise<void>
  onCancel: () => void
}

const EmailForm = ({ account, googleAccounts, projects, onSubmit, onCancel }: EmailFormProps) => {
  const [formData, setFormData] = useState({
    name: account?.name || '',
    email_address: account?.email_address || '',
    account_type: account?.account_type || 'imap' as 'imap' | 'gmail',
    imap_server: account?.imap_server || '',
    imap_port: (account?.imap_port ?? 993) as number | '',
    username: account?.username || '',
    password: '',
    use_ssl: account?.use_ssl ?? true,
    smtp_server: account?.smtp_server || '',
    smtp_port: (account?.smtp_port ?? 587) as number | '',
    google_account_id: account?.google_account_id || undefined as number | undefined,
    folders: account?.folders || [],
    tags: account?.tags || [],
    check_interval: account?.check_interval ?? 60,
    send_enabled: account?.send_enabled ?? false,
    project_id: account?.project_id || undefined as number | undefined,
    sensitivity: account?.sensitivity || 'basic' as 'public' | 'basic' | 'internal' | 'confidential' | 'hidden',
    llm_key: undefined as LLMKeyChoice | undefined,
  })
  const { testEmailAccount, listGmailFolders } = useSources()
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [availableFolders, setAvailableFolders] = useState<ImapFolder[]>([])

  const [foldersLoading, setFoldersLoading] = useState(false)
  const [foldersError, setFoldersError] = useState<string | null>(null)
  const [folderReload, setFolderReload] = useState(0)

  useEffect(() => {
    if (formData.account_type !== 'gmail' || !formData.google_account_id) return
    let cancelled = false
    setAvailableFolders([])
    setFoldersLoading(true)
    setFoldersError(null)
    listGmailFolders(formData.google_account_id).then(folders => {
      if (!cancelled) setAvailableFolders(folders)
    }).catch(e => {
      if (!cancelled) setFoldersError(e instanceof Error ? e.message : 'Failed to load Gmail folders')
    }).finally(() => {
      if (!cancelled) setFoldersLoading(false)
    })
    return () => { cancelled = true }
  }, [formData.account_type, formData.google_account_id, listGmailFolders, folderReload])

  // Editing an IMAP account lists its folders straight away; the test endpoint uses the stored password.
  useEffect(() => {
    if (!account || account.account_type !== 'imap') return
    let cancelled = false
    testEmailAccount({
      id: account.id,
      imap_server: account.imap_server ?? '',
      imap_port: account.imap_port ?? 993,
      username: account.username ?? '',
      use_ssl: account.use_ssl ?? true,
    }).then(result => {
      if (!cancelled && result.status === 'success' && result.folders) setAvailableFolders(result.folders)
    }, () => {})
    return () => { cancelled = true }
  }, [account, testEmailAccount])

  const handleTestResult = (result: EmailAccountTestResult) => {
    if (result.status !== 'success' || !result.folders) return
    setAvailableFolders(result.folders)
    // Pre-select sensible defaults (INBOX + Sent) only when the user hasn't
    // already chosen folders, so editing an existing account is non-destructive.
    if (formData.folders.length === 0) {
      setFormData(fd => ({ ...fd, folders: defaultSyncFolders(result.folders!) }))
    }
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setSubmitting(true)
    setError(null)
    try {
      const data: any = {
        name: formData.name,
        email_address: formData.email_address,
        account_type: formData.account_type,
        folders: formData.folders,
        tags: formData.tags,
        check_interval: formData.check_interval,
        send_enabled: formData.send_enabled,
        project_id: formData.project_id ?? null,
        sensitivity: formData.sensitivity,
        ...(formData.llm_key !== undefined ? { llm_key: formData.llm_key } : {}),
      }

      if (formData.account_type === 'imap') {
        data.imap_server = formData.imap_server
        data.imap_port = formData.imap_port
        data.username = formData.username
        data.use_ssl = formData.use_ssl
        if (formData.password) {
          data.password = formData.password
        }
        data.smtp_server = formData.smtp_server || null
        data.smtp_port = formData.smtp_port || null
      } else {
        data.google_account_id = formData.google_account_id
      }

      await onSubmit(data)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to save')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal title={account ? 'Edit email account' : 'Add email account'} onClose={onCancel}>
      <form onSubmit={handleSubmit} className="space-y-4">
        {error && <Notice tone="error">{error}</Notice>}

        <Field label="Name">
          <Input
            type="text"
            value={formData.name}
            onChange={e => setFormData({ ...formData, name: e.target.value })}
            required
          />
        </Field>

        <Field label="Account type">
          <Select
            value={formData.account_type}
            onChange={e => setFormData({ ...formData, account_type: e.target.value as 'imap' | 'gmail' })}
            disabled={!!account}
          >
            <option value="imap">IMAP (standard email)</option>
            <option value="gmail">Gmail (OAuth)</option>
          </Select>
        </Field>

        {formData.account_type === 'imap' ? (
          <>
            <Field label="Email address">
              <Input
                type="email"
                value={formData.email_address}
                onChange={e => setFormData({ ...formData, email_address: e.target.value })}
                required
                disabled={!!account}
              />
            </Field>

            <FieldRow>
              <Field label="IMAP server">
                <Input
                  type="text"
                  value={formData.imap_server}
                  onChange={e => setFormData({ ...formData, imap_server: e.target.value })}
                  required
                  placeholder="imap.example.com"
                />
              </Field>
              <Field label="Port">
                <Input
                  type="number"
                  value={formData.imap_port}
                  onChange={e => setFormData({ ...formData, imap_port: numberValue(e.target.value) })}
                  required
                />
              </Field>
            </FieldRow>

            <Field label="Username">
              <Input
                type="text"
                value={formData.username}
                onChange={e => setFormData({ ...formData, username: e.target.value })}
                required
              />
            </Field>

            <Field label={<>
                Password {account && <span className="text-slate-500">(leave blank to keep current)</span>}</>}>
              <Input
                type="password"
                value={formData.password}
                onChange={e => setFormData({ ...formData, password: e.target.value })}
                required={!account}
              />
            </Field>

            <TestConnectionButton
              onTest={() => testEmailAccount({
                id: account?.id,
                imap_server: formData.imap_server,
                imap_port: Number(formData.imap_port),
                username: formData.username,
                password: formData.password || undefined,
                use_ssl: formData.use_ssl,
              })}
              onResult={handleTestResult}
            />

            <FolderPicker
              folders={availableFolders}
              selected={formData.folders}
              onChange={folders => setFormData({ ...formData, folders })}
              emptyHint={availableFolders.length > 0
                ? 'Leave all unchecked to sync only INBOX.'
                : 'Test the connection to choose folders; otherwise only INBOX is synced.'}
            />

            <Checkbox checked={formData.use_ssl} onChange={e => setFormData({ ...formData, use_ssl: e.target.checked })} label="Use implicit TLS (otherwise STARTTLS)" />

            <FieldRow>
              <Field label={<>
                  SMTP server <span className="text-slate-500">(optional)</span></>}
                hint="For sending email. Inferred from the IMAP server when not set.">
                <Input
                  type="text"
                  value={formData.smtp_server}
                  onChange={e => setFormData({ ...formData, smtp_server: e.target.value })}
                  placeholder="smtp.example.com"
                />
              </Field>
              <Field label="SMTP port">
                <Input
                  type="number"
                  value={formData.smtp_port}
                  onChange={e => setFormData({ ...formData, smtp_port: numberValue(e.target.value) })}
                />
              </Field>
            </FieldRow>
          </>
        ) : (
          googleAccounts.length === 0 ? (
            <Hint>
              No Google accounts connected. <Link to="/sources" className="text-primary hover:underline">Connect one on the Accounts tab</Link> first.
            </Hint>
          ) : (
            <Field label="Google account" hint="Gmail uses OAuth for secure access. The email address will be set automatically.">
                <Select
                  value={formData.google_account_id || ''}
                  onChange={e => {
                    const googleAccountId = parseInt(e.target.value) || undefined
                    const googleAccount = googleAccounts.find(ga => ga.id === googleAccountId)
                    setFormData({
                      ...formData,
                      google_account_id: googleAccountId,
                      folders: [],
                      email_address: googleAccount?.email || formData.email_address,
                    })
                  }}
                  required
                >
                  <option value="">Select a Google account...</option>
                  {googleAccounts.map(ga => (
                    <option key={ga.id} value={ga.id}>{ga.email}</option>
                  ))}
                </Select>
            </Field>
          )
        )}

        {formData.account_type === 'gmail' && formData.google_account_id && (
          <>
            <Button type="button" disabled={foldersLoading} onClick={() => setFolderReload(n => n + 1)}>
              {foldersLoading ? 'Loading folders...' : 'Refresh folders'}
            </Button>
            {foldersError && <Notice tone="error">{foldersError}</Notice>}
            {availableFolders.length > 0 && (
              <FolderPicker folders={availableFolders} selected={formData.folders}
                onChange={folders => setFormData({ ...formData, folders })}
                emptyHint="Leave all unchecked to sync all mail except Spam and Trash." />
            )}
            <Hint>Gmail folders are labels. Messages in any selected label are synced. A message stays in Memory when it is archived or loses the label, and is removed once it is deleted or moved to Spam or Trash.</Hint>
          </>
        )}

        <SyncScheduleFields value={formData} onChange={setFormData} />

        <Field label="Tags">
          <TagsInput
            tags={formData.tags}
            onChange={tags => setFormData({ ...formData, tags })}
          />
        </Field>

        <FieldRow>
          <ProjectField hint="Project for access control" value={formData.project_id} projects={projects}
            onChange={project_id => setFormData({ ...formData, project_id })} />
          <Field label="Sensitivity" hint="Visibility level for emails from this account">
            <SensitivitySelect value={formData.sensitivity} onChange={sensitivity => setFormData({ ...formData, sensitivity })}>
              <option value="hidden">Hidden (excluded from search)</option>
            </SensitivitySelect>
          </Field>
        </FieldRow>

        <LLMKeyField value={account?.llm_key} onChange={llm_key => setFormData({ ...formData, llm_key })} />

        <Checkbox checked={formData.send_enabled} onChange={e => setFormData({ ...formData, send_enabled: e.target.checked })}
          label="Enable sending emails from this account" />

        <FormActions>
          <Button type="button" onClick={onCancel}>Cancel</Button>
          <Button variant="primary"
            type="submit"
            disabled={submitting || (formData.account_type === 'gmail' && googleAccounts.length === 0)}
          >
            {submitting ? 'Saving...' : 'Save'}
          </Button>
        </FormActions>
      </form>
    </Modal>
  )
}

export default EmailPanel
