import { useState, useEffect, useCallback } from 'react'
import { useSlack, SlackWorkspace, SlackWorkspaceApp, SlackChannel, SlackChannelUpdate, SlackWorkspaceUpdate } from '@/hooks/useSlack'
import { useSlackWizard, SlackAppResponse } from '@/hooks/useSlackWizard'
import { Project } from '@/hooks/useProjects'
import { AccessSelects, CollectSelect, PauseButton, PUSH_CAUSES, PushBadge, SyncButton, SyncFailure, formatRelativeTime, lazySubList, useBusy, useSourceProjects } from '../shared'
import { LLMKeyField } from '../LLMKeyField'
import { Field, Select, Hint, Badge, Button, ConfirmButton, EmptyState, ErrorState, ExpandToggle, Input, List, LoadingState, Row, RowError, Section, SubList, ToggleGroup, Tone, cx, useActionNotice, useSubmit } from '@/components/shared/ui'
import { useSourcesContext } from '../context'
import { SlackAppWizard } from './SlackAppWizard'

export const SlackPanel = () => {
  const { userId, refreshCounts } = useSourcesContext()
  const {
    listWorkspaces,
    updateWorkspace,
    deleteWorkspace,
    triggerSync,
    listChannels,
    updateChannel,
  } = useSlack()
  const listProjects = useSourceProjects()
  const { getApp, listApps, deleteApp } = useSlackWizard()

  const [workspaces, setWorkspaces] = useState<SlackWorkspace[]>([])
  const [apps, setApps] = useState<SlackAppResponse[]>([])
  const [channelsByWorkspace, setChannelsByWorkspace] = useState<Record<string, SlackChannel[] | Error>>({})
  const [projects, setProjects] = useState<Project[]>([])
  const [expandedWorkspace, setExpandedWorkspace] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [wizardOpen, setWizardOpen] = useState(false)
  const [resume, setResume] = useState<{ app: SlackAppResponse; connected: boolean } | null>(null)
  const { run, notice } = useActionNotice({ floating: true })

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [workspacesData, projectsData, appsData] = await Promise.all([
        listWorkspaces(userId),
        listProjects(),
        listApps(),
      ])
      setWorkspaces(workspacesData)
      setProjects(projectsData)
      setApps(appsData)
      setLoaded(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load workspaces')
    } finally {
      setLoading(false)
      refreshCounts()
    }
  }, [listWorkspaces, listProjects, listApps, userId, refreshCounts])

  useEffect(() => {
    loadData()
  }, [loadData])

  // Listen for OAuth completion via BroadcastChannel.
  // The events endpoint scopes the channel name to slack-oauth-{user_id}
  // (§4 S12) so the oauth-complete event doesn't leak across tenants.
  useEffect(() => {
    if (userId === null || userId === undefined) return
    const channel = new BroadcastChannel(`slack-oauth-${userId}`)
    channel.onmessage = (event) => {
      if (event.data?.type === 'oauth-complete') {
        loadData()
      }
    }
    return () => channel.close()
  }, [loadData, userId])

  const loadChannels = async (workspaceId: string) => {
    if (Array.isArray(channelsByWorkspace[workspaceId])) return
    setChannelsByWorkspace(prev => Object.fromEntries(Object.entries(prev).filter(([id]) => id !== workspaceId)))
    try {
      const channels = await listChannels(workspaceId)
      setChannelsByWorkspace(prev => ({ ...prev, [workspaceId]: channels }))
    } catch (e) {
      setChannelsByWorkspace(prev => ({ ...prev, [workspaceId]: e instanceof Error ? e : new Error(String(e)) }))
    }
  }

  const handleConnect = () => {
    // Per-app wizard flow: register a SlackApp first, then OAuth into it.
    // No env-var single-app `/slack/authorize` endpoint anymore.
    setResume(null)
    setWizardOpen(true)
  }

  const handleResumeSetup = (app: SlackWorkspaceApp) => run(async () => {
    setResume({ app: await getApp(app.id), connected: true })
    setWizardOpen(true)
  })

  // Reload even on cancel: the wizard may already have created an app, which must show as unfinished.
  const closeWizard = () => {
    setWizardOpen(false)
    setResume(null)
    loadData()
  }

  const handleDeleteApp = (app: SlackAppResponse) => run(async () => {
    await deleteApp(app.id)
    loadData()
  })

  const handleDisconnect = (workspace: SlackWorkspace) => run(async () => {
    await deleteWorkspace(workspace.id)
    loadData()
  })

  const handleToggleCollect = (workspace: SlackWorkspace) => run(async () => {
    await updateWorkspace(workspace.id, { collect_messages: !workspace.collect_messages })
    loadData()
    // Refresh channels if loaded (inheritance may have changed)
    if (channelsByWorkspace[workspace.id]) {
      const channels = await listChannels(workspace.id)
      setChannelsByWorkspace(prev => ({ ...prev, [workspace.id]: channels }))
    }
  })

  // The row shows a failed update next to the workspace.
  const handleUpdateWorkspace = async (workspace: SlackWorkspace, updates: SlackWorkspaceUpdate) => {
    await updateWorkspace(workspace.id, updates)
    loadData()
  }

  const handleSync = (workspace: SlackWorkspace) => run(async () => {
    await triggerSync(workspace.id)
    // Reload to show updated sync status
    loadData()
  }, 'Sync queued')

  const handleUpdateChannel = (channel: SlackChannel, updates: SlackChannelUpdate) => run(async () => {
    await updateChannel(channel.id, updates)

    // Refresh channels
    const channels = await listChannels(channel.workspace_id)
    setChannelsByWorkspace(prev => ({ ...prev, [channel.workspace_id]: channels }))
  })

  // Owned apps with no workspace: unfinished, or their workspace was removed. They still hold their
  // client ID, so they must be visible to be reconnected or deleted rather than re-registered.
  const connectedAppIds = new Set(workspaces.flatMap(w => w.apps.map(a => a.id)))
  const idleApps = apps.filter(app => app.is_owner && !connectedAppIds.has(app.id))

  const body = loading && !loaded ? <LoadingState /> : error ? <ErrorState message={error} onRetry={loadData} /> : (
    <Section title="Slack" actions={<Button variant="primary" onClick={handleConnect}>Connect workspace</Button>}>
      {notice}

      {idleApps.length > 0 && (
        <List>
          {idleApps.map(app => {
            const live = EVENTS_LIVE.includes(app.setup_state)
            return (
              <Row key={app.id} title={app.name}
                badges={live ? <Badge>No workspace</Badge> : <Badge tone="warning">Setup incomplete</Badge>}
                meta={[live ? 'Its workspace was disconnected' : 'No workspace connected yet']}
                actions={<>
                  <Button size="sm" onClick={() => { setResume({ app, connected: false }); setWizardOpen(true) }}>{live ? 'Reconnect' : 'Resume setup'}</Button>
                  <ConfirmButton confirm={`Delete the Slack app "${app.name}"?`} onConfirm={() => handleDeleteApp(app)} />
                </>} />
            )
          })}
        </List>
      )}

      {workspaces.length > 0 ? (
        <List separate>
          {workspaces.map(workspace => (
            <WorkspaceRow
              key={workspace.id}
              workspace={workspace}
              channels={channelsByWorkspace[workspace.id]}
              onRetryChannels={() => loadChannels(workspace.id)}
              projects={projects}
              expanded={expandedWorkspace === workspace.id}
              onToggleExpand={() => {
                setExpandedWorkspace(expandedWorkspace === workspace.id ? null : workspace.id)
                if (expandedWorkspace !== workspace.id) {
                  loadChannels(workspace.id)
                }
              }}
              onToggleCollect={() => handleToggleCollect(workspace)}
              onUpdateWorkspace={(updates) => handleUpdateWorkspace(workspace, updates)}
              onSync={() => handleSync(workspace)}
              onResumeSetup={handleResumeSetup}
              onDisconnect={() => handleDisconnect(workspace)}
              onUpdateChannel={handleUpdateChannel}
            />
          ))}
        </List>
      ) : idleApps.length === 0 && (
        <EmptyState
          message="No Slack workspaces connected. Connect a workspace to start collecting messages."
          actionLabel="Connect workspace"
          onAction={handleConnect}
        />
      )}
    </Section>
  )

  // The wizard sits outside the load states so a reload (e.g. on OAuth completion) doesn't remount it mid-setup.
  return <>
    {wizardOpen && (
      <SlackAppWizard
        key={resume?.app.id ?? 'new'}
        initialApp={resume?.app}
        initialAppConnected={resume?.connected}
        onComplete={closeWizard}
        onCancel={closeWizard}
      />
    )}
    {body}
  </>
}

// Apps whose push events are verified; the others are reached only by polling.
const EVENTS_LIVE = ['live', 'degraded']

type CollectionStatus = 'Not collecting' | 'Sync failing' | 'Stale' | 'Waiting for first sync' | 'Collecting'

const STATUS_TONES: Record<CollectionStatus, Tone> = {
  'Not collecting': 'danger',
  'Sync failing': 'danger',
  Stale: 'warning',
  'Waiting for first sync': 'neutral',
  Collecting: 'success',
}

const collectionStatus = (workspace: SlackWorkspace): CollectionStatus | null => {
  if (!workspace.collect_messages) return null
  if (workspace.poll_blocker) return 'Not collecting'
  if (workspace.sync_error) return 'Sync failing'
  if (workspace.sync_stale) return 'Stale'
  if (!workspace.last_sync_at) return 'Waiting for first sync'
  return 'Collecting'
}

const SWEEP_CHOICES: [number, string][] = [
  [3600, 'Every hour'],
  [21600, 'Every 6 hours'],
  [43200, 'Every 12 hours'],
  [86400, 'Daily (default)'],
  [604800, 'Weekly'],
]

const sweepLabel = (seconds: number) => (seconds % 3600 === 0 ? `Every ${seconds / 3600} hours` : `Every ${Math.round(seconds / 60)} minutes`)

type ChannelKind = 'all' | 'channels' | 'private' | 'dms'

const CHANNEL_KINDS: { value: ChannelKind; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'channels', label: 'Channels' },
  { value: 'private', label: 'Private' },
  { value: 'dms', label: 'DMs' },
]

const KIND_TYPES: Record<Exclude<ChannelKind, 'all'>, SlackChannel['channel_type'][]> = {
  channels: ['channel'],
  private: ['private_channel'],
  dms: ['dm', 'mpim'],
}

interface WorkspaceCardProps {
  workspace: SlackWorkspace
  channels: SlackChannel[] | Error | undefined
  onRetryChannels: () => void
  projects: Project[]
  expanded: boolean
  onToggleExpand: () => void
  onToggleCollect: () => Promise<unknown>
  onUpdateWorkspace: (updates: SlackWorkspaceUpdate) => Promise<unknown>
  onSync: () => Promise<unknown>
  onResumeSetup: (app: SlackWorkspaceApp) => void
  onDisconnect: () => void
  onUpdateChannel: (channel: SlackChannel, updates: SlackChannelUpdate) => Promise<unknown>
}

const WorkspaceRow = ({
  workspace,
  channels,
  onRetryChannels,
  projects,
  expanded,
  onToggleExpand,
  onToggleCollect,
  onUpdateWorkspace,
  onSync,
  onResumeSetup,
  onDisconnect,
  onUpdateChannel,
}: WorkspaceCardProps) => {
  const [toggling, handleToggle] = useBusy(onToggleCollect)
  const update = useSubmit()
  const [filter, setFilter] = useState('')
  const [kind, setKind] = useState<ChannelKind>('all')
  const sweep = workspace.event_reconcile_interval_seconds ?? 86400
  const shownChannels = Array.isArray(channels)
    ? channels.filter(c => (kind === 'all' || KIND_TYPES[kind].includes(c.channel_type))
      && c.name.toLowerCase().includes(filter.trim().toLowerCase()))
    : []
  const filtering = filter.trim() !== '' || kind !== 'all'

  const status = collectionStatus(workspace)
  const readOnly = !workspace.can_manage
  const eventlessApps = workspace.apps.filter(app => !EVENTS_LIVE.includes(app.setup_state))
  const lastEventAt = workspace.apps.map(app => app.last_event_at).filter(Boolean).sort().at(-1) ?? null

  return (
    <Row
      title={workspace.name}
      badges={<>
        {status ? <Badge tone={STATUS_TONES[status]}>{status}</Badge> : <Badge>Paused</Badge>}
        {workspace.apps.map(app => EVENTS_LIVE.includes(app.setup_state)
          ? <PushBadge key={app.id} setup="ok" deliveries={app} causes={PUSH_CAUSES.slack} detail={`${app.name}:`} />
          : workspace.collect_messages && !workspace.poll_blocker && (
            <PushBadge key={app.id} setup="none" causes={PUSH_CAUSES.slack}
              detail={`Push events aren't set up for ${app.name}, so new messages arrive on the periodic poll.${app.is_owner ? '' : " Ask the app's owner to finish its setup."}`} />
          ))}
      </>}
      meta={[
        workspace.domain && `${workspace.domain}.slack.com`,
        `${workspace.channel_count} channels`,
        `${workspace.connected_users} connected users`,
        workspace.last_sync_at && `Last sync: ${formatRelativeTime(workspace.last_sync_at)}`,
        lastEventAt && `Last event: ${formatRelativeTime(lastEventAt)}`,
      ]}
      actions={<>
        <AccessSelects projectId={workspace.project_id} sensitivity={workspace.sensitivity} projects={projects} disabled={readOnly} busy={update.busy}
          onChange={changes => update.submit(() => onUpdateWorkspace(changes))} />
        <LLMKeyField compact disabled={readOnly} value={workspace.llm_key} onChange={llm_key => update.submit(() => onUpdateWorkspace({ llm_key }))} />
        <PauseButton active={workspace.collect_messages} onClick={handleToggle} disabled={readOnly || toggling} />
        {eventlessApps.filter(app => app.is_owner).map(app => (
          <Button key={app.id} size="sm" onClick={() => onResumeSetup(app)} title={`Resume the setup wizard for ${app.name}`}>
            Finish event setup
          </Button>
        ))}
        {workspace.user_connected && <>
          <SyncButton onSync={onSync} label="Sync now" />
          <ConfirmButton confirm={`Remove your connection to "${workspace.name}"? Messages are still collected through other members' connections, if any.`} onConfirm={onDisconnect}>Disconnect</ConfirmButton>
        </>}
      </>}
    >
      {update.error && <RowError live>{update.error}</RowError>}
      {!workspace.user_connected && <Hint>You are not connected to this workspace, so there is no connection of yours to sync or disconnect.</Hint>}
      {readOnly && <Hint>Only this workspace's owner (the first user to connect it) or an admin can change its settings. You see its public channels and your own DMs and private channels, whose collection you can switch off.</Hint>}
      {workspace.collect_messages && workspace.poll_blocker && <RowError>Not collecting: {workspace.poll_blocker}</RowError>}
      <SyncFailure status={workspace} />
      {workspace.apps.filter(app => app.push_missing_since).map(app => (
        <RowError key={app.id}>Polling stored messages {app.name}'s events never delivered, so they arrived late.</RowError>
      ))}
      <Field label="Background sweep frequency">
        <Select value={sweep} disabled={readOnly || update.busy}
          onChange={e => update.submit(() => onUpdateWorkspace({ event_reconcile_interval_seconds: Number(e.target.value) }))}>
          {/* A value set through the API still shows, rather than reading as the first choice */}
          {!SWEEP_CHOICES.some(([seconds]) => seconds === sweep) && <option value={sweep}>{sweepLabel(sweep)}</option>}
          {SWEEP_CHOICES.map(([seconds, label]) => <option key={seconds} value={seconds}>{label}</option>)}
        </Select>
      </Field>
      <Hint>
        Verified events ingest new messages as they arrive. This sweep checks enabled channels for history and missed messages.
        Until every connected polling app has received an event in the last day, the existing polling frequency is used.
        Events only cover channels accessible to the subscribed bot or user. Sync now runs a sweep immediately.
        {workspace.effective_sync_interval_seconds != null && ` Current scheduled interval: ${Math.round(workspace.effective_sync_interval_seconds / 60)} minutes.`}
      </Hint>
      <SubList
        indent
        title={<ExpandToggle expanded={expanded} onClick={onToggleExpand}>Channels ({workspace.channel_count})</ExpandToggle>}
        actions={expanded && Array.isArray(channels) && channels.length > 0 && <>
          <Input type="search" aria-label="Filter channels" placeholder="Filter channels..." className="w-48 py-1 text-xs"
            value={filter} onChange={e => setFilter(e.target.value)} />
          <ToggleGroup label="Channel type" options={CHANNEL_KINDS} value={kind} onChange={setKind} />
        </>}
        {...(expanded ? lazySubList(channels, 'channels', onRetryChannels) : {})}
        {...(expanded && filtering && { empty: 'No channels match' })}
      >
        {expanded && shownChannels.map(channel => (
          <ChannelRow
            key={channel.id}
            channel={channel}
            projects={projects}
            workspaceCollecting={workspace.collect_messages}
            readOnly={readOnly}
            onUpdate={(updates) => onUpdateChannel(channel, updates)}
          />
        ))}
      </SubList>
    </Row>
  )
}

interface ChannelRowProps {
  channel: SlackChannel
  projects: Project[]
  workspaceCollecting: boolean
  readOnly: boolean
  onUpdate: (updates: SlackChannelUpdate) => Promise<unknown>
}

const ChannelRow = ({ channel, projects, workspaceCollecting, readOnly, onUpdate }: ChannelRowProps) => {
  const [updating, update] = useBusy(onUpdate)

  const typeIcon = {
    channel: '#',
    dm: '💬',
    private_channel: '🔒',
    mpim: '👥',
  }[channel.channel_type] || '#'
  // The icon is decorative; screen readers get the type as text.
  const typeName = { dm: 'Direct message', private_channel: 'Private channel', mpim: 'Group DM' }[channel.channel_type]

  return (
    <Row
      className="py-2"
      muted={channel.is_archived}
      title={<span className={cx(channel.is_private && 'italic')}><span aria-hidden="true" className="text-slate-500 mr-1">{typeIcon}</span><span>{channel.name}</span>{typeName && <span className="sr-only"> ({typeName})</span>}</span>}
      badges={<>
        {channel.is_archived && <Badge>Archived</Badge>}
        {readOnly && !channel.effective_collect && <Badge>Not collected</Badge>}
      </>}
      actions={<>
        <AccessSelects projectId={channel.project_id} sensitivity={channel.sensitivity} projects={projects} disabled={readOnly || channel.is_archived} busy={updating}
          onChange={update} />
        {readOnly && channel.can_switch_off
          ? channel.effective_collect && (
            <ConfirmButton size="sm" confirm={`Stop collecting ${channel.name}? Only the workspace owner can turn it back on.`}
              confirmLabel="Stop collecting" onConfirm={() => update({ collect_messages: false })}>Stop collecting</ConfirmButton>
          )
          : <CollectSelect value={channel.collect_messages} inherited={workspaceCollecting} disabled={readOnly || channel.is_archived} busy={updating}
            onChange={collect_messages => update({ collect_messages })} />}
      </>}
    />
  )
}

export default SlackPanel
