// @vitest-environment jsdom
import { describe, it, expect, vi } from 'vitest'
import React from 'react'
import { render, screen, within, fireEvent } from '@testing-library/react'
import Header from './page'

const SECTIONS = ['Experience', 'Skills', 'Hackathons', 'Projects', 'Contact']

describe('Header navigation', () => {
  it('displays links to the portfolio sections', () => {
    render(React.createElement(Header))
    const nav = screen.getByRole('navigation')
    const buttons = within(nav).getAllByRole('button')
    const labels = buttons.map((button) => button.textContent.trim())
    expect(labels).toEqual(SECTIONS)
  })

  it('dispatches a warp-travel navigation event when a section link is clicked', () => {
    const listener = vi.fn()
    window.addEventListener('warp-travel', listener)
    render(React.createElement(Header))
    const nav = screen.getByRole('navigation')
    const projectsButton = within(nav).getByText('Projects')
    fireEvent.click(projectsButton)
    expect(listener).toHaveBeenCalledTimes(1)
    const event = listener.mock.calls[0][0]
    expect(event.type).toBe('warp-travel')
    expect(event.detail.destination).toBe('PROJECTS SECTOR')
  })
})
