import { useCallback } from 'react'
import { useMCP } from './useMCP'

export interface TeamProject {
  id: number
  title: string
  state: string
  repo_path: string | null
}

export interface TeamOwner {
  id: number
  identifier: string
  display_name: string | null
  contributor_status?: string
}

export interface Team {
  id: number
  name: string
  slug: string
  description: string | null
  owner_id: number | null
  owner: TeamOwner | null
  tags: string[]
  is_active: boolean
  created_at: string | null
  archived_at: string | null
  members?: TeamMember[]
  member_count?: number
  projects?: TeamProject[]
  project_count?: number
}

export interface TeamMember {
  id: number
  identifier: string
  display_name: string
  contributor_status?: string
  role?: string
}

export interface TeamCreate {
  name: string
  slug?: string
  description?: string
  owner?: string | number
  tags?: string[]
}

export interface TeamUpdate {
  name?: string
  description?: string
  owner?: string | number | null
  tags?: string[]
  is_active?: boolean
}

/** A save that succeeded, with anything it couldn't resolve (e.g. an unknown owner). */
export interface TeamSaved {
  team?: Team
  warnings?: string[]
}

// What people_fetch lists of each of a person's teams
export type PersonTeam = Pick<Team, 'id' | 'slug' | 'name'>

export interface TeamFilters {
  tags?: string[]
  include_inactive?: boolean
  include_projects?: boolean
}

export const useTeams = () => {
  const { mcpCall } = useMCP()

  const listTeams = useCallback(async (filters: TeamFilters = {}): Promise<Team[]> => {
    const result = await mcpCall<{ teams?: Team[] }[]>('teams_list_all', {
      tags: filters.tags,
      include_inactive: filters.include_inactive ?? false,
      include_projects: filters.include_projects ?? false,
    })
    return result[0]?.teams ?? []
  }, [mcpCall])

  const getTeam = useCallback(async (team: string | number, includeMembers = true, includeProjects = false): Promise<Team | null> => {
    const result = await mcpCall<{ team?: Team }[]>('teams_fetch', {
      team,
      include_members: includeMembers,
      include_projects: includeProjects,
    })
    return result[0]?.team ?? null
  }, [mcpCall])

  const createTeam = useCallback(async (data: TeamCreate): Promise<TeamSaved> => {
    const result = await mcpCall<TeamSaved[]>('teams_upsert', { ...data, create_only: true })
    return result[0] ?? {}
  }, [mcpCall])

  const updateTeam = useCallback(async (team: string | number, data: TeamUpdate): Promise<TeamSaved> => {
    // The upsert identifies the team by slug and requires a name
    const existing = await getTeam(team, false, false)
    if (!existing) throw new Error('Team not found')
    const result = await mcpCall<TeamSaved[]>('teams_upsert', {
      ...data,
      name: data.name ?? existing.name,
      slug: existing.slug,
    })
    return result[0] ?? {}
  }, [mcpCall, getTeam])

  /**
   * Add a person to a team with a specific role.
   * @param team - Team slug or ID
   * @param person - Person identifier or ID
   * @param role - Team role: "member", "lead", or "admin" (default: "member")
   *               Maps to project access: member->contributor, lead->manager, admin->admin
   */
  const addMember = useCallback(async (team: string | number, person: string | number, role: 'member' | 'lead' | 'admin' = 'member'): Promise<void> => {
    await mcpCall('teams_team_add_member', { team, person, role })
  }, [mcpCall])

  const removeMember = useCallback(async (team: string | number, person: string | number): Promise<void> => {
    await mcpCall('teams_team_remove_member', { team, person })
  }, [mcpCall])

  const listMembers = useCallback(async (team: string | number): Promise<TeamMember[]> => {
    const result = await mcpCall<{ team?: Team }[]>('teams_fetch', {
      team,
      include_members: true,
      include_projects: false,
    })
    return result[0]?.team?.members ?? []
  }, [mcpCall])

  const getPersonTeams = useCallback(async (person: string | number): Promise<PersonTeam[]> => {
    const result = await mcpCall<{ teams?: PersonTeam[] }[]>('people_fetch', {
      identifier: person,
      include_teams: true,
    })
    return result[0]?.teams ?? []
  }, [mcpCall])

  // Project-Team associations
  const listProjectTeams = useCallback(async (project: number): Promise<Team[]> => {
    const result = await mcpCall<{ project?: { teams?: Team[] } }[]>('projects_fetch', {
      project_id: project,
      include_teams: true,
    })
    return result[0]?.project?.teams ?? []
  }, [mcpCall])

  const assignTeamToProject = useCallback(async (project: number, teamId: number): Promise<void> => {
    const currentTeamIds = (await listProjectTeams(project)).map(t => t.id)
    if (currentTeamIds.includes(teamId)) return
    await mcpCall('projects_upsert', {
      project_id: project,
      team_ids: [...currentTeamIds, teamId],
    })
  }, [mcpCall, listProjectTeams])

  const unassignTeamFromProject = useCallback(async (project: number, teamId: number): Promise<void> => {
    const currentTeamIds = (await listProjectTeams(project)).map(t => t.id)
    if (!currentTeamIds.includes(teamId)) return
    const newTeamIds = currentTeamIds.filter(id => id !== teamId)
    if (newTeamIds.length === 0) throw new Error('Cannot remove the last team - projects require at least one team')
    await mcpCall('projects_upsert', {
      project_id: project,
      team_ids: newTeamIds,
    })
  }, [mcpCall, listProjectTeams])

  return {
    listTeams,
    getTeam,
    createTeam,
    updateTeam,
    addMember,
    removeMember,
    listMembers,
    getPersonTeams,
    listProjectTeams,
    assignTeamToProject,
    unassignTeamFromProject,
  }
}
