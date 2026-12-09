import { describe, it, expect, vi } from 'vitest'
import { screen, within } from '@testing-library/react'
import { Link, Route, Routes } from 'react-router-dom'
import { renderWithRouter } from '@/test/utils'
import { AppShell } from './AppShell'

describe('AppShell section drawer', () => {
  it('keeps Tab inside the open drawer and returns focus to the toggle on Escape', async () => {
    const { user } = renderWithRouter(<AppShell user={null} onLogout={vi.fn()} hasScope={() => false} />, { initialEntries: ['/dashboard'] })
    const toggle = screen.getByRole('button', { name: 'Sections' })
    await user.click(toggle)

    const drawer = screen.getByRole('dialog', { name: 'Sections' })
    const links = within(drawer).getAllByRole('link')
    expect(links[0]).toHaveFocus()
    await user.tab({ shift: true })
    expect(links[links.length - 1]).toHaveFocus()

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(toggle).toHaveFocus()
  })
})

describe('AppShell navigation focus', () => {
  const renderRoutes = () => renderWithRouter(
    <Routes>
      <Route element={<AppShell user={null} onLogout={vi.fn()} hasScope={() => false} />}>
        <Route path="/a" element={<><Link to="/b">To B</Link><Link to="/c">To C</Link><Link to="/a?x=1">Same page</Link></>} />
        <Route path="/b" element={<p>Page B</p>} />
        <Route path="/c" element={<input aria-label="Autofocused" autoFocus />} />
      </Route>
    </Routes>,
    { initialEntries: ['/a'] },
  )

  it.each([
    ['To B', () => screen.getByRole('main')],
    ['To C', () => screen.getByRole('textbox', { name: 'Autofocused' })],
    ['Same page', () => screen.getByRole('link', { name: 'Same page' })],
  ])('after following %s, focus is on the expected element', async (link, focused) => {
    const { user } = renderRoutes()
    await user.click(screen.getByRole('link', { name: link }))
    expect(focused()).toHaveFocus()
  })
})
