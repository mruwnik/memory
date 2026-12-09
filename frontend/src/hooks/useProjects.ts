import { useCallback } from 'react'
import { useMCP } from './useMCP'

// Types for Projects
export interface ProjectTeam {
  id: number
  name: string
  slug: string
  member_count: number | null
}

export interface ProjectOwner {
  id: number
  identifier: string
  display_name: string | null
}

export interface JournalEntry {
  id: number
  target_type: 'source_item' | 'project' | 'team' | 'poll'
  target_id: number
  creator_id: number | null
  project_id: number | null
  content: string
  private: boolean
  created_at: string
}

export interface Project {
  id: number
  title: string
  description: string | null
  state: 'open' | 'closed'
  // GitHub info (null for standalone projects)
  repo_path: string | null
  github_id: number | null
  number: number | null
  // Hierarchy
  parent_id: number | null
  children_count: number
  // Owner and due date
  owner_id: number | null
  due_on: string | null  // ISO datetime string
  doc_url: string | null
  owner?: ProjectOwner | null
  // Teams (optional)
  teams?: ProjectTeam[]
  // Journal entries (optional)
  journal_entries?: JournalEntry[]
}

export interface ProjectTreeNode {
  id: number
  title: string
  description: string | null
  state: string
  doc_url: string | null
  repo_path: string | null
  parent_id: number | null
  children: ProjectTreeNode[]
}

export interface ProjectCreate {
  title: string
  team_ids: number[]  // Required: list of team IDs to assign this project to
  description?: string | null
  state?: 'open' | 'closed'
  parent_id?: number | null
  owner_id?: number | null
  due_on?: string | null  // ISO datetime string
  doc_url?: string | null
}

export interface ProjectUpdate {
  title?: string
  description?: string | null
  state?: 'open' | 'closed'
  parent_id?: number | null
  clear_parent?: boolean  // If true, removes the parent
  owner_id?: number | null  // null = clear owner
  due_on?: string | null  // ISO datetime string
  clear_due_on?: boolean  // If true, removes the due date
  doc_url?: string | null  // null = clear doc URL
}

export interface ProjectFilters {
  state?: 'open' | 'closed'
  parent_id?: number  // Use 0 for root-level only
  include_teams?: boolean
  limit?: number
  offset?: number
  search?: string
}

type ProjectResult = { project?: Project }

const unwrap = <T,>(result: T[] | undefined, fallback: string): T => {
  const r = result?.[0]
  if (!r) throw new Error(fallback)
  return r
}

const PROJECT_PAGE = 500

export const useProjects = () => {
  const { mcpCall } = useMCP()

  // Pickers and the Projects page need every project (every GitHub milestone is one, so an org passes 100
  // quickly): without an explicit limit, keep paging until a short page.
  const fetchAll = useCallback(async <T,>(field: 'projects' | 'tree', args: Record<string, unknown>, limit?: number, offset?: number): Promise<T[]> => {
    const page = async (pageOffset: number | undefined, pageLimit: number | undefined) => {
      const result = await mcpCall<Partial<Record<'projects' | 'tree', T[]>>[]>('projects_list_all', {
        ...args, limit: pageLimit, offset: pageOffset,
      })
      return result?.[0]?.[field] || []
    }
    if (limit !== undefined) return page(offset, limit)
    const all: T[] = []
    for (let start = offset ?? 0; ; start += PROJECT_PAGE) {
      const items = await page(start, PROJECT_PAGE)
      all.push(...items)
      if (items.length < PROJECT_PAGE) return all
    }
  }, [mcpCall])

  const listProjects = useCallback((options: ProjectFilters = {}): Promise<Project[]> => fetchAll<Project>('projects', {
    state: options.state,
    parent_id: options.parent_id,
    include_teams: options.include_teams ?? false,
    search: options.search,
  }, options.limit, options.offset), [fetchAll])

  const getProjectTree = useCallback((options?: {
    state?: 'open' | 'closed'
  }): Promise<ProjectTreeNode[]> => fetchAll<ProjectTreeNode>('tree', { state: options?.state, as_tree: true }), [fetchAll])

  const getProject = useCallback(async (
    id: number,
    options: { includeTeams?: boolean; includeJournal?: boolean } = {}
  ): Promise<{ project: Project | null; journal_entries?: JournalEntry[] }> => {
    const result = await mcpCall<{ project: Project | null; journal_entries?: JournalEntry[] }[]>('projects_fetch', {
      project_id: id,
      include_teams: options.includeTeams ?? false,
      include_journal: options.includeJournal ?? false,
    })
    const r = unwrap(result, 'Failed to load project')
    return { project: r.project || null, journal_entries: r.journal_entries }
  }, [mcpCall])

  const createProject = useCallback(async (data: ProjectCreate): Promise<Project | undefined> => {
    const result = await mcpCall<ProjectResult[]>('projects_upsert', { ...data, state: data.state ?? 'open' })
    return unwrap(result, 'Failed to create project').project
  }, [mcpCall])

  const updateProject = useCallback(async (id: number, data: ProjectUpdate): Promise<Project | undefined> => {
    const result = await mcpCall<ProjectResult[]>('projects_upsert', { ...data, project_id: id })
    return unwrap(result, 'Failed to update project').project
  }, [mcpCall])

  const deleteProject = useCallback(async (id: number): Promise<void> => {
    unwrap(await mcpCall<ProjectResult[]>('projects_delete', { project_id: id }), 'Failed to delete project')
  }, [mcpCall])

  return {
    listProjects,
    getProjectTree,
    getProject,
    createProject,
    updateProject,
    deleteProject,
  }
}
