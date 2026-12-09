import type { Module } from '@/hooks/useModule'
import { NAV_SECTIONS, activeItem } from '@/components/shared/nav'
import { ButtonLink, EmptyState, Page } from '@/components/shared/ui'

const sectionTitle = (path: string) => activeItem(NAV_SECTIONS.flatMap(s => s.items), path, '')?.title ?? 'Unavailable'

/** Stands in for a route whose module is off, so a bookmark or shared link says why instead of bouncing home. */
export const ModuleOff = ({ path, module, isAdmin }: { path: string; module: Module; isAdmin: boolean }) => {
  return (
    <Page title={sectionTitle(path)}>
      <EmptyState
        message={<>This page needs the <code>{module}</code> module, which is off on this server. {isAdmin ? 'Turn it on in Server settings.' : 'Ask an admin to turn it on.'}</>}
        action={isAdmin ? <ButtonLink to="/server-settings">Open Server settings</ButtonLink> : undefined}
      />
    </Page>
  )
}

/** Stands in for a route the user lacks the scope for, so a shared link doesn't look broken. */
export const NoAccess = ({ path, scope }: { path: string; scope: string }) => (
  <Page title={sectionTitle(path)}>
    <EmptyState message={<>You don't have access to this page: it needs the <code>{scope}</code> scope. Ask an admin to grant it.</>} />
  </Page>
)

export const NotFound = () => (
  <Page title="Page not found">
    <EmptyState message="There's no page at this address. The link may be mistyped or out of date."
      action={<ButtonLink to="/dashboard">Go to the dashboard</ButtonLink>} />
  </Page>
)
