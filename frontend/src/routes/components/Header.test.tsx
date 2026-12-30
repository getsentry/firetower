import {QueryClient, QueryClientProvider} from '@tanstack/react-query';
import {createMemoryHistory, createRouter, RouterProvider} from '@tanstack/react-router';
import {act, render, screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {beforeEach, describe, expect, it, vi} from 'vitest';

import {routeTree} from '../../routeTree.gen';
import type {IncidentDetail} from '../$incidentId/queries/incidentDetailQueryOptions';
import type {AvailabilityData} from '../availability/queries/availabilityQueryOptions';
import type {CurrentUser} from '../queries/currentUserQueryOptions';
import type {PaginatedIncidents} from '../queries/incidentsQueryOptions';

const {mockApiGet} = vi.hoisted(() => ({mockApiGet: vi.fn()}));
vi.mock('../../api', () => ({
  Api: {
    get: mockApiGet,
  },
}));

const mockIncidents: PaginatedIncidents = {
  count: 2,
  next: null,
  previous: null,
  results: [
    {
      id: 'INC-1247',
      title: 'Database Connection Pool Exhausted',
      description:
        'Users experiencing 500 errors when trying to access their dashboard. Database connection pool appears to be exhausted, causing new requests to timeout.',
      status: 'Active',
      severity: 'P1',
      service_tier: null,
      created_at: '2024-08-27T18:14:00Z',
      is_private: false,
      captain: null,
    },
    {
      id: 'INC-1246',
      title: 'SSL Certificate Renewal Failed',
      description:
        'Automated SSL certificate renewal process failed for api.example.com. Manual intervention required to restore HTTPS access.',
      status: 'Mitigated',
      severity: 'P2',
      service_tier: null,
      created_at: '2024-08-27T15:32:00Z',
      is_private: true,
      captain: null,
    },
  ],
};

const mockIncidentDetail: IncidentDetail = {
  id: 'INC-1247',
  title: 'Database Connection Pool Exhausted',
  description:
    'Users experiencing 500 errors when trying to access their dashboard. Database connection pool appears to be exhausted, causing new requests to timeout.',
  impact_summary: 'High - affecting 30% of users',
  status: 'Active',
  severity: 'P1',
  service_tier: null,
  created_at: '2024-08-27T18:14:00Z',
  updated_at: '2024-08-27T19:30:00Z',
  is_private: false,
  affected_service_tags: ['Authentication', 'Database'],
  affected_region_tags: [],
  root_cause_tags: ['Connection pool exhaustion', 'Memory leak in connection handler'],
  impact_type_tags: [],
  participants: [
    {
      name: 'John Doe',
      avatar_url: 'https://example.com/avatar.jpg',
      role: 'Captain',
      email: 'john@example.com',
    },
  ],
  external_links: {
    slack: 'https://slack.com/archives/C123456',
  },
  time_started: null,
  time_detected: null,
  time_analyzed: null,
  time_mitigated: null,
  time_recovered: null,
  total_downtime: null,
};

const mockCurrentUser: CurrentUser = {
  name: 'Test User',
  avatar_url: null,
};

const mockAvailability: AvailabilityData = {
  months: [
    {
      label: 'Apr 2026',
      start: '2026-04-01',
      end: '2026-04-30',
      regions: [],
    },
  ],
  quarters: [],
  years: [],
};

const STORAGE_KEY = 'firetower_list_search';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
    },
  },
});

function createTestRouter(initialPath = '/') {
  return createRouter({
    routeTree,
    context: {
      queryClient,
    },
    history: createMemoryHistory({
      initialEntries: [initialPath],
    }),
  });
}

const renderRoute = async (initialPath = '/') => {
  const router = createTestRouter(initialPath);
  await router.load();
  await act(async () => {
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    );
  });
};

describe('Header - Root Route (Incident List)', () => {
  beforeEach(() => {
    queryClient.clear();
    sessionStorage.clear();
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });
  });

  it('shows nav tabs and centered logo without back button', async () => {
    await renderRoute('/');

    expect(await screen.findByText('INC-1247')).toBeInTheDocument();

    expect(screen.getByAltText('Firetower')).toBeInTheDocument();

    expect(screen.getByText('Incidents')).toBeInTheDocument();
    expect(screen.getByText('Availability')).toBeInTheDocument();

    expect(screen.queryByText('All Incidents')).not.toBeInTheDocument();
    expect(screen.queryByText('←')).not.toBeInTheDocument();
  });

  it('stores search params in sessionStorage when filtering', async () => {
    const user = userEvent.setup();
    await renderRoute('/');

    await screen.findByText('INC-1247');

    const reviewButton = screen.getByTestId('filter-review');
    await user.click(reviewButton);

    const stored = sessionStorage.getItem(STORAGE_KEY);
    expect(stored).not.toBeNull();

    const parsed = JSON.parse(stored!);
    expect(parsed).toEqual({status: ['Postmortem']});
  });

  it('stores empty search params in sessionStorage on initial load', async () => {
    await renderRoute('/');

    await screen.findByText('INC-1247');

    const stored = sessionStorage.getItem(STORAGE_KEY);
    expect(stored).not.toBeNull();

    const parsed = JSON.parse(stored!);
    expect(parsed).toEqual({});
  });
});

describe('Header - Availability Route', () => {
  beforeEach(() => {
    queryClient.clear();
    sessionStorage.clear();
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/availability/') {
        return Promise.resolve(mockAvailability);
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });
  });

  it('shows nav tabs with Availability active', async () => {
    await renderRoute('/availability');

    expect(await screen.findByText('Availability by Region')).toBeInTheDocument();

    expect(screen.getByText('Incidents')).toBeInTheDocument();
    expect(screen.getByText('Availability')).toBeInTheDocument();

    expect(screen.queryByText('All Incidents')).not.toBeInTheDocument();
    expect(screen.queryByText('←')).not.toBeInTheDocument();
  });
});

describe('Header - Incident Detail Route', () => {
  beforeEach(() => {
    queryClient.clear();
    sessionStorage.clear();
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/incidents/INC-1247/') {
        return Promise.resolve({incident: mockIncidentDetail});
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });
  });

  it('shows back button with centered logo', async () => {
    await renderRoute('/INC-1247');

    expect(
      await screen.findByText('Database Connection Pool Exhausted')
    ).toBeInTheDocument();

    expect(screen.getByAltText('Firetower')).toBeInTheDocument();

    expect(screen.getByText('All Incidents')).toBeInTheDocument();
    expect(screen.getByText('←')).toBeInTheDocument();
  });

  it('back button links to root without search params when sessionStorage is empty', async () => {
    await renderRoute('/INC-1247');

    await screen.findByText('Database Connection Pool Exhausted');

    const backButton = screen.getByText('All Incidents').closest('a');
    expect(backButton).toHaveAttribute('href', '/');
  });

  it('back button preserves search params from sessionStorage', async () => {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify({status: ['Postmortem']}));

    await renderRoute('/INC-1247');

    await screen.findByText('Database Connection Pool Exhausted');

    const backButton = screen.getByText('All Incidents').closest('a');
    const href = backButton?.getAttribute('href');

    expect(href).toContain('status');
    expect(href).toContain('Postmortem');
  });

  it('navigates back to list with preserved filters', async () => {
    const user = userEvent.setup();
    await renderRoute('/');

    await screen.findByText('INC-1247');

    const reviewButton = screen.getByTestId('filter-review');
    await user.click(reviewButton);

    expect(reviewButton).toHaveAttribute('aria-selected', 'true');

    const incidentLink = screen.getByText('INC-1247').closest('a');
    expect(incidentLink).not.toBeNull();
    await user.click(incidentLink!);

    await screen.findByText('Database Connection Pool Exhausted');

    const backButton = screen.getByText('All Incidents').closest('a');
    expect(backButton).not.toBeNull();
    await user.click(backButton!);

    await screen.findByText('INC-1247');

    const reviewButtonAfterNav = screen.getByTestId('filter-review');
    expect(reviewButtonAfterNav).toHaveAttribute('aria-selected', 'true');
  });
});

describe('Header - User Avatar', () => {
  beforeEach(() => {
    queryClient.clear();
    sessionStorage.clear();
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });
  });

  it('displays user avatar with initials when no avatar_url', async () => {
    await renderRoute('/');

    await screen.findByText('INC-1247');

    // Wait for avatar to load (after Suspense resolves)
    expect(await screen.findByText('TU', {}, {timeout: 3000})).toBeInTheDocument();
  });

  it('displays user avatar with image when avatar_url is provided', async () => {
    const userWithAvatar: CurrentUser = {
      name: 'John Doe',
      avatar_url: 'https://example.com/avatar.jpg',
    };

    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(userWithAvatar);
      }
      return Promise.reject(new Error('Not found'));
    });

    await renderRoute('/');

    await screen.findByText('INC-1247');

    // Wait for avatar to load (after Suspense resolves)
    const avatar = await screen.findByAltText('John Doe', {}, {timeout: 3000});
    expect(avatar).toBeInTheDocument();
    expect(avatar).toHaveAttribute('src', 'https://example.com/avatar.jpg');
  });

  it('shows avatar on incident detail page', async () => {
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/incidents/INC-1247/') {
        return Promise.resolve({incident: mockIncidentDetail});
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });

    await renderRoute('/INC-1247');

    await screen.findByText('Database Connection Pool Exhausted');

    // Wait for avatar to load (after Suspense resolves)
    expect(await screen.findByText('TU', {}, {timeout: 3000})).toBeInTheDocument();
  });
});

describe('Header - sessionStorage Handling', () => {
  beforeEach(() => {
    queryClient.clear();
    sessionStorage.clear();
    mockApiGet.mockImplementation((args: {path: string}) => {
      if (args.path === '/ui/incidents/') {
        return Promise.resolve(mockIncidents);
      }
      if (args.path === '/ui/incidents/INC-1247/') {
        return Promise.resolve({incident: mockIncidentDetail});
      }
      if (args.path === '/ui/users/me/') {
        return Promise.resolve(mockCurrentUser);
      }
      return Promise.reject(new Error('Not found'));
    });
  });

  it('handles invalid JSON in sessionStorage gracefully', async () => {
    sessionStorage.setItem(STORAGE_KEY, '{invalid json}');

    await renderRoute('/INC-1247');

    await screen.findByText('Database Connection Pool Exhausted');

    expect(screen.getByText('All Incidents')).toBeInTheDocument();

    const backButton = screen.getByText('All Incidents').closest('a');
    expect(backButton).toHaveAttribute('href', '/');
  });

  it('handles missing sessionStorage gracefully', async () => {
    await renderRoute('/INC-1247');

    await screen.findByText('Database Connection Pool Exhausted');

    expect(screen.getByText('All Incidents')).toBeInTheDocument();

    const backButton = screen.getByText('All Incidents').closest('a');
    expect(backButton).toHaveAttribute('href', '/');
  });

  it('updates sessionStorage when filters change', async () => {
    const user = userEvent.setup();
    await renderRoute('/');

    await screen.findByText('INC-1247');

    let stored = sessionStorage.getItem(STORAGE_KEY);
    let parsed = JSON.parse(stored!);
    expect(parsed).toEqual({});

    const reviewButton = screen.getByTestId('filter-review');
    await user.click(reviewButton);

    stored = sessionStorage.getItem(STORAGE_KEY);
    parsed = JSON.parse(stored!);
    expect(parsed).toEqual({status: ['Postmortem']});

    const closedButton = screen.getByTestId('filter-closed');
    await user.click(closedButton);

    stored = sessionStorage.getItem(STORAGE_KEY);
    parsed = JSON.parse(stored!);
    expect(parsed).toEqual({status: ['Done', 'Canceled']});
  });
});
