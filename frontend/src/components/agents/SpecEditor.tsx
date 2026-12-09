import { useEffect, useRef, useState } from 'react'
import { externalToolName, type AgentSpec, type Catalog, type ExternalServer, type ModelEntry, type Reasoning } from '@/hooks/useAgents'
import { ServerStatusBadge } from './ServerStatusBadge'
import { KeyPicker, providerOf } from './KeyPicker'
import { Link } from 'react-router-dom'
import { Checkbox, Field, Fieldset, Input, MultiSelect, Notice, Select, Textarea } from '@/components/shared/ui'

const REASONING_ORDER: Reasoning[] = ['off', 'low', 'medium', 'high']
const REASONING_LABELS: Record<Reasoning, string> = { off: 'Off', low: 'Low', medium: 'Medium', high: 'High' }

interface Props {
  value: AgentSpec
  catalog: Catalog
  onChange: (spec: AgentSpec) => void
  // Told whether every field currently holds a valid value, so callers can block saving.
  onValidityChange?: (valid: boolean) => void
}

const toggle = (list: string[], item: string) => (list.includes(item) ? list.filter(x => x !== item) : [...list, item])

// Quiet on purpose: most memory tools don't declare readOnlyHint yet, so nearly every tool carries it.
const SideEffects = () => <span className="text-xs text-slate-500 whitespace-nowrap">· side effects</span>

// Mirrors spec.DENIED_TOOL_PREFIXES: never callable inside a run, on any server.
const isDenied = (tool: string) => tool.startsWith('agent_')

/** The spec's external servers with `tool` toggled on `server`; a server left with no tools is dropped. */
const toggleExternal = (servers: AgentSpec['mcp_servers'], serverId: number, tool: string): AgentSpec['mcp_servers'] => {
  const current = servers.find(s => s.server_id === serverId)?.tools ?? []
  const tools = toggle(current, tool)
  const others = servers.filter(s => s.server_id !== serverId)
  return tools.length ? [...others, { server_id: serverId, tools }] : others
}

function ExternalServers({ servers, value, onChange }: {
  servers: ExternalServer[]
  value: AgentSpec['mcp_servers']
  onChange: (servers: AgentSpec['mcp_servers']) => void
}) {
  return (
    <Fieldset legend="External MCP servers">
      {servers.length === 0 && (
        <div className="text-sm text-slate-500">No MCP servers yet. <Link className="text-primary hover:underline" to="/agents/servers">Add one</Link></div>
      )}
      <div className="space-y-2">
        {servers.map(server => {
          const selected = value.find(s => s.server_id === server.id)?.tools ?? []
          return (
            <div key={server.id} className="border border-slate-200 rounded p-2">
              <div className="flex items-center gap-2 text-sm">
                <Link className="font-medium text-primary" to={`/agents/servers/${server.id}`}>{server.name}</Link>
                <ServerStatusBadge status={server.status} />
              </div>
              {selected.length > 0 && server.status !== 'connected' && (
                <div className="text-xs text-amber-700 mt-1">Runs using this server fail until it is connected again.</div>
              )}
              <div className="grid grid-cols-2 md:grid-cols-3 gap-1 mt-1">
                {server.tools.map(tool => (
                  <Checkbox key={tool.name} className="flex-wrap min-w-0"
                    disabled={isDenied(tool.name)} checked={selected.includes(tool.name)}
                    onChange={() => onChange(toggleExternal(value, server.id, tool.name))}
                    label={<>
                      <span className="font-mono break-all">{tool.name}</span>
                      {isDenied(tool.name) && <span className="text-xs text-slate-500">agent_* tools are never allowed in runs</span>}
                      {!tool.read_only && <SideEffects />}
                      {tool.description && <span className="basis-full text-xs text-slate-500 line-clamp-2">{tool.description}</span>}
                    </>} />
                ))}
              </div>
            </div>
          )
        })}
      </div>
    </Fieldset>
  )
}

const formatJson = (value: unknown) => (value === null ? '' : JSON.stringify(value, null, 2))

function JsonField({ id, label, value, onChange, onError, className }: {
  id: string
  label: string
  value: unknown
  onChange: (parsed: unknown) => void
  onError: (invalid: boolean) => void
  className: string
}) {
  const [text, setText] = useState(() => formatJson(value))
  const [error, setError] = useState<string | null>(null)
  const ref = useRef<HTMLTextAreaElement>(null)
  const serialized = JSON.stringify(value)
  // Shows the value as stored (e.g. normalised by the server on save), but never rewrites what the user is typing.
  // Keyed on the serialized value because the object's identity changes on every parent render.
  useEffect(() => {
    if (document.activeElement === ref.current) return
    setText(formatJson(value))
    setError(null)
    onError(false)
  }, [serialized])
  return (
    <Field label={label} error={error}>
      <Textarea ref={ref} id={id} className={`${className} font-mono`} value={text}
        onChange={e => {
          setText(e.target.value)
          const trimmed = e.target.value.trim()
          try {
            const parsed = trimmed ? JSON.parse(trimmed) : null
            setError(null)
            onError(false)
            onChange(parsed)
          } catch {
            setError('Not valid JSON')
            onError(true)
          }
        }} />
    </Field>
  )
}

/** A required whole-number setting: while the box is empty or not a number, the spec keeps its last valid value. */
function IntField({ label, value, onChange, onError, ...props }: {
  label: string
  value: number
  onChange: (n: number) => void
  onError: (invalid: boolean) => void
  min?: string
  max?: number | string
}) {
  const [text, setText] = useState(String(value))
  useEffect(() => { setText(t => (Number(t) === value && t !== '' ? t : String(value))) }, [value])
  const error = text.trim() === '' ? 'Required' : Number.isInteger(Number(text)) ? null : 'Enter a whole number'
  return (
    <Field label={label} error={error}>
      <Input type="number" value={text} {...props}
        onChange={e => {
          const next = e.target.value
          setText(next)
          const valid = next.trim() !== '' && Number.isInteger(Number(next))
          onError(!valid)
          if (valid) onChange(Number(next))
        }} />
    </Field>
  )
}

const outOfRange = (n: number | null, min: number, max?: number) =>
  n === null || (n >= min && (max === undefined || n <= max)) ? null : max === undefined ? `At least ${min}` : `Between ${min} and ${max}`

const isAmount = (text: string | null) => !text || /^\d+(\.\d+)?$/.test(text.trim())
const AMOUNT_ERROR = 'Enter an amount in dollars, like 2.50'

/** The spec adjusted to what `model` accepts, so a model switch never leaves an invalid setting. */
const fitToModel = (spec: AgentSpec, model: ModelEntry | undefined): AgentSpec => {
  if (!model) return spec
  const levels = model.capabilities.reasoning_levels
  return {
    ...spec,
    model: model.model,
    reasoning: levels.includes(spec.reasoning) ? spec.reasoning : levels.includes('medium') ? 'medium' : levels[0],
    temperature: model.capabilities.sampling_params ? spec.temperature : null,
    max_output_tokens:
      spec.max_output_tokens !== null && spec.max_output_tokens > model.capabilities.max_output_tokens
        ? null
        : spec.max_output_tokens,
    // A pinned key belongs to one provider.
    provider_key:
      typeof spec.provider_key === 'number' && providerOf(spec.model) !== providerOf(model.model) ? null : spec.provider_key,
  }
}

export function SpecEditor({ value, catalog, onChange, onValidityChange }: Props) {
  const [invalidFields, setInvalidFields] = useState<Record<string, boolean>>({})
  const [toolFilter, setToolFilter] = useState('')
  const model = catalog.models.find(m => m.model === value.model)
  // Save is a plain button, so the inputs' min/max are checked here rather than by the browser.
  const rangeErrors = {
    temperature: outOfRange(value.temperature, 0, 2),
    maxOutputTokens: outOfRange(value.max_output_tokens, 1, model?.capabilities.max_output_tokens),
    runsPerHour: outOfRange(value.max_runs_per_hour, 1, catalog.ceilings.max_runs_per_hour),
  }
  const costsValid = isAmount(value.max_cost_usd) && isAmount(value.max_cost_usd_per_day)
  const inRange = !Object.values(rangeErrors).some(Boolean)
  useEffect(() => {
    onValidityChange?.(costsValid && inRange && !Object.values(invalidFields).some(Boolean))
  }, [invalidFields, costsValid, inRange, onValidityChange])
  const fieldError = (id: string) => (invalid: boolean) => setInvalidFields(prev => ({ ...prev, [id]: invalid }))
  // A model retired from the catalog keeps the settings it was saved with.
  const levels = model ? REASONING_ORDER.filter(l => model.capabilities.reasoning_levels.includes(l)) : [value.reasoning]
  const toolNames = [...catalog.builtins, ...catalog.tools.map(t => t.name)]
  const unlistedTools = value.tools.filter(t => !toolNames.includes(t))
  const shownTools = toolNames.filter(name => name.toLowerCase().includes(toolFilter.trim().toLowerCase()))
  const sideEffects = new Set(catalog.tools.filter(t => !t.read_only).map(t => t.name))
  const servers = catalog.mcp_servers
  const externalNames = value.mcp_servers.flatMap(s => s.tools.map(t => externalToolName(s.server_id, t)))
  // spec.validate accepts only exposed, non-builtin tools as finish tools.
  const finishCandidates = [
    ...value.tools.filter(t => !catalog.builtins.includes(t)).map(t => ({ value: t, label: t })),
    ...value.mcp_servers.flatMap(s => s.tools.map(t => ({
      value: externalToolName(s.server_id, t),
      label: `${t} (${servers.find(srv => srv.id === s.server_id)?.name ?? `server ${s.server_id}`})`,
    }))),
  ]
  // Dropping a tool from the allowlist also drops it as a finish tool, so the spec never names an unexposed one.
  const set = (patch: Partial<AgentSpec>) => {
    const next = { ...value, ...patch }
    const exposed = new Set([...next.tools, ...next.mcp_servers.flatMap(s => s.tools.map(t => externalToolName(s.server_id, t)))])
    onChange({ ...next, finish: { ...next.finish, tools: next.finish.tools.filter(t => exposed.has(t)) } })
  }
  const externalWrites = value.mcp_servers.some(s =>
    s.tools.some(t => !servers.find(srv => srv.id === s.server_id)?.tools.find(x => x.name === t)?.read_only))
  // Untrusted input + private data + a way out: injected text could exfiltrate.
  const exfiltrationRisk = externalNames.length > 0
    && value.tools.some(t => !catalog.builtins.includes(t))
    && (value.tools.includes('web_fetch') || value.tools.some(t => sideEffects.has(t)) || externalWrites)

  return (
    <div className="space-y-4">
      <Field label="System prompt">
        <Textarea className="h-40 font-mono" value={value.system_prompt}
          onChange={e => set({ system_prompt: e.target.value })} />
      </Field>
      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
        <Field label="Model">
          <Select value={value.model}
            onChange={e => onChange(fitToModel(value, catalog.models.find(m => m.model === e.target.value)))}>
            {!model && <option value={value.model}>{value.model} (unavailable)</option>}
            {catalog.models.map(m => <option key={m.model} value={m.model}>{m.model}</option>)}
          </Select>
        </Field>
        <Field label="Reasoning">
          <Select value={value.reasoning}
            onChange={e => set({ reasoning: e.target.value as Reasoning })}>
            {levels.map(l => <option key={l} value={l}>{REASONING_LABELS[l]}</option>)}
          </Select>
        </Field>
        <Field label="Temperature" hint={!model?.capabilities.sampling_params && "This model doesn't take temperature"} error={rangeErrors.temperature}>
          <Input type="number" step="0.1" min="0" max="2"
            disabled={!model?.capabilities.sampling_params}
            value={value.temperature ?? ''}
            onChange={e => set({ temperature: e.target.value === '' ? null : Number(e.target.value) })} />
        </Field>
        <Field label="Max output tokens" error={rangeErrors.maxOutputTokens}>
          <Input type="number" min="1" max={model?.capabilities.max_output_tokens}
            placeholder="auto"
            value={value.max_output_tokens ?? ''}
            onChange={e => set({ max_output_tokens: e.target.value === '' ? null : Number(e.target.value) })} />
        </Field>
      </div>

      {!model && (
        <Notice tone="warning">{value.model} is no longer offered. Runs fail until you pick another model.</Notice>
      )}

      <div className="md:w-1/2">
        <KeyPicker value={value} catalog={catalog} onChange={provider_key => set({ provider_key })} />
      </div>

      <Fieldset legend="Tools">
        <div className="text-sm text-slate-600">
          {value.tools.length ? `Selected (${value.tools.length}): ${value.tools.join(', ')}` : 'No tools selected.'}
        </div>
        <Input type="search" aria-label="Filter tools" placeholder="Filter tools..." className="sm:w-72"
          value={toolFilter} onChange={e => setToolFilter(e.target.value)} />
        <div className="grid grid-cols-2 md:grid-cols-3 gap-1 max-h-64 overflow-y-auto border border-slate-200 rounded p-2">
          {unlistedTools.map(name => (
            <Checkbox key={name} className="flex-wrap min-w-0" checked onChange={() => set({ tools: toggle(value.tools, name) })}
              label={<><span className="font-mono break-all">{name}</span><span className="text-xs text-amber-700">no longer available</span></>} />
          ))}
          {shownTools.map(name => (
            <Checkbox key={name} className="flex-wrap min-w-0" checked={value.tools.includes(name)}
              onChange={() => set({ tools: toggle(value.tools, name) })}
              label={<><span className="font-mono break-all">{name}</span>{sideEffects.has(name) && <SideEffects />}</>} />
          ))}
          {shownTools.length === 0 && <div className="text-sm text-slate-500">No tools match.</div>}
        </div>
      </Fieldset>

      <ExternalServers servers={servers} value={value.mcp_servers} onChange={mcp_servers => set({ mcp_servers })} />
      {exfiltrationRisk && (
        <Notice tone="warning">
          External tool output is untrusted. With your private data and a way to send it out (web_fetch or a tool with
          side effects), instructions hidden in that output could leak it. Keep the allowlist narrow.
        </Notice>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
        <Field label="Finish">
          <Select value={value.finish.mode}
            onChange={e => set({ finish: { mode: e.target.value as 'answer' | 'tool', tools: [] } })}>
            <option value="answer">Final answer</option>
            <option value="tool">A finish tool succeeds</option>
          </Select>
        </Field>
        {value.finish.mode === 'tool' && (
          <Field className="sm:col-span-2 md:col-span-3" label="Finish tools"
            hint={finishCandidates.length
              ? 'The run ends when one of these succeeds. Only tools allowed above are offered.'
              : 'Allow some tools above first; only allowed tools can finish a run.'}>
            <MultiSelect options={finishCandidates} value={value.finish.tools} placeholder="Search allowed tools..."
              onChange={tools => set({ finish: { mode: 'tool', tools } })} />
          </Field>
        )}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-4 gap-3">
        <IntField label="Max turns" min="1" max="200" value={value.max_turns}
          onError={fieldError('spec-turns')} onChange={max_turns => set({ max_turns })} />
        <Field label="Max $ per run" error={isAmount(value.max_cost_usd) ? null : AMOUNT_ERROR}>
          <Input inputMode="decimal" value={value.max_cost_usd ?? ''}
            placeholder={catalog.ceilings.default_user_key_run_cost_usd}
            onChange={e => set({ max_cost_usd: e.target.value || null })} />
        </Field>
        <Field label="Max $ per day" error={isAmount(value.max_cost_usd_per_day) ? null : AMOUNT_ERROR}>
          <Input inputMode="decimal" value={value.max_cost_usd_per_day ?? ''}
            placeholder="optional"
            onChange={e => set({ max_cost_usd_per_day: e.target.value || null })} />
        </Field>
        <Field label={`Max runs per hour (≤ ${catalog.ceilings.max_runs_per_hour})`} error={rangeErrors.runsPerHour}>
          <Input type="number" min="1" max={catalog.ceilings.max_runs_per_hour}
            placeholder={String(catalog.ceilings.max_runs_per_hour)} value={value.max_runs_per_hour ?? ''}
            onChange={e => set({ max_runs_per_hour: e.target.value ? Number(e.target.value) : null })} />
        </Field>
        <IntField label={`Timeout (s, ≤ ${catalog.ceilings.max_timeout_sec})`} min="1" max={catalog.ceilings.max_timeout_sec}
          value={value.timeout_sec} onError={fieldError('spec-timeout')} onChange={timeout_sec => set({ timeout_sec })} />
      </div>

      <JsonField id="spec-schema" label="Result schema (JSON, optional)" className="h-24"
        value={value.result_schema} onError={fieldError('spec-schema')}
        onChange={parsed => set({ result_schema: parsed as AgentSpec['result_schema'] })} />
      <JsonField id="spec-extras" label="Provider extras (JSON)" className="h-16"
        value={value.provider_extras} onError={fieldError('spec-extras')}
        onChange={parsed => set({ provider_extras: (parsed ?? {}) as AgentSpec['provider_extras'] })} />
    </div>
  )
}
