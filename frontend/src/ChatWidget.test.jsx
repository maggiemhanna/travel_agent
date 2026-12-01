/**
 * @fileoverview Component tests for the Conversational AI `ChatWidget.jsx`.
 * Verifies toggle behavior, multi-turn `session_id` persistence, `filter`,
 * `filter_smart`, and `inspiration` decision handling, and error resilience.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./apiClient', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    postWithRegionalFailover: vi.fn(),
  };
});

import ChatWidget from './ChatWidget';
import { API_V1_PREFIX, postWithRegionalFailover } from './apiClient';

const SAMPLE_FLIGHTS = [
  { airline: 'Air France', flight_number: 'AF006', stops: 0, price: '€520' },
  { airline: 'Delta', flight_number: 'DL265', stops: 1, price: '$610' },
  { airline: 'United', flight_number: 'UA057', stops: 2, price: '850 EUR' },
];

const DEFAULT_SEARCH_PARAMS = {
  origin: 'Paris',
  destination: 'New York',
  departure_date: '2027-03-10',
  return_date: '2027-03-20',
  passengers: 1,
  direct: false,
  max_price: '',
  max_stops: '',
};

/**
 * Renders `ChatWidget` with mocked parent state setters and returns both the
 * Testing Library result and mock handles.
 *
 * @param {object} [overrides={}] - Optional prop overrides.
 * @returns {object} Render result and mock functions.
 */
function renderChatWidget(overrides = {}) {
  const props = {
    flights: SAMPLE_FLIGHTS,
    setFlights: vi.fn(),
    searchParams: DEFAULT_SEARCH_PARAMS,
    setSearchParams: vi.fn(),
    fetchFlights: vi.fn(),
    setCurrentPage: vi.fn(),
    ...overrides,
  };
  const view = render(<ChatWidget {...props} />);
  return { ...view, props };
}

/**
 * Helper to type a prompt into the chat input and submit the form.
 *
 * @param {string} message - User message text to send.
 */
function sendMessage(message) {
  const input = screen.getByPlaceholderText(/Ask AI to filter results\.\.\./i);
  fireEvent.change(input, { target: { value: message } });
  fireEvent.click(screen.getByRole('button', { name: 'Send' }));
}

describe('ChatWidget', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('toggles chat panel open and closed via the floating action button', () => {
    const { container } = renderChatWidget();
    const fab = container.querySelector('.chat-fab');
    const panel = container.querySelector('.chat-panel');

    expect(fab).toHaveTextContent('💬');
    expect(panel).not.toHaveClass('open');

    fireEvent.click(fab);
    expect(fab).toHaveTextContent('❌');
    expect(panel).toHaveClass('open');

    fireEvent.click(fab);
    expect(fab).toHaveTextContent('💬');
    expect(panel).not.toHaveClass('open');
  });

  it('sends user messages and persists session_id across multi-turn requests', async () => {
    postWithRegionalFailover
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          session_id: 'session-xyz-123',
          results: {
            agent_decision: 'continue',
            agent_response: 'Sure! What budget do you have in mind?',
          },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          session_id: 'session-xyz-123',
          results: {
            agent_decision: 'continue',
            agent_response: 'Got it, looking for budget-friendly options.',
          },
        }),
      });

    renderChatWidget();

    sendMessage('Can you help me choose?');
    expect(await screen.findByText('Sure! What budget do you have in mind?')).toBeInTheDocument();

    expect(postWithRegionalFailover).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        path: `${API_V1_PREFIX}/run-conversational`,
        payload: expect.objectContaining({
          user_message: 'Can you help me choose?',
          flights_input: SAMPLE_FLIGHTS,
        }),
      })
    );
    expect(postWithRegionalFailover.mock.calls[0][0].payload).not.toHaveProperty('session_id');

    sendMessage('Around 600 EUR');
    expect(
      await screen.findByText('Got it, looking for budget-friendly options.')
    ).toBeInTheDocument();

    expect(postWithRegionalFailover).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        payload: expect.objectContaining({
          session_id: 'session-xyz-123',
          user_message: 'Around 600 EUR',
        }),
      })
    );
  });

  it('applies filter decisions for max_price, direct, and max_stops', async () => {
    postWithRegionalFailover
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          results: {
            agent_decision: 'filter',
            filter_type: 'max_price',
            filter_value: 650,
            agent_response: 'Filtered to flights under 650.',
          },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          results: {
            agent_decision: 'filter',
            filter_type: 'direct',
            filter_value: true,
            agent_response: 'Showing direct flights only.',
          },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          results: {
            agent_decision: 'filter',
            filter_type: 'max_stops',
            filter_value: 1,
            agent_response: 'Showing flights with at most 1 stop.',
          },
        }),
      });

    const { props } = renderChatWidget();

    // 1. max_price filter
    sendMessage('under 650');
    expect(await screen.findByText('Filtered to flights under 650.')).toBeInTheDocument();
    expect(props.setFlights).toHaveBeenLastCalledWith([SAMPLE_FLIGHTS[0], SAMPLE_FLIGHTS[1]]);
    expect(props.setCurrentPage).toHaveBeenLastCalledWith(1);
    const maxPriceUpdater = props.setSearchParams.mock.calls[0][0];
    expect(maxPriceUpdater(DEFAULT_SEARCH_PARAMS)).toEqual(
      expect.objectContaining({ max_price: '650' })
    );

    // 2. direct filter
    sendMessage('direct only');
    expect(await screen.findByText('Showing direct flights only.')).toBeInTheDocument();
    expect(props.setFlights).toHaveBeenLastCalledWith([SAMPLE_FLIGHTS[0]]);
    const directUpdater = props.setSearchParams.mock.calls[1][0];
    expect(directUpdater(DEFAULT_SEARCH_PARAMS)).toEqual(
      expect.objectContaining({ direct: true })
    );

    // 3. max_stops filter
    sendMessage('max 1 stop');
    expect(await screen.findByText('Showing flights with at most 1 stop.')).toBeInTheDocument();
    expect(props.setFlights).toHaveBeenLastCalledWith([SAMPLE_FLIGHTS[0], SAMPLE_FLIGHTS[1]]);
    const maxStopsUpdater = props.setSearchParams.mock.calls[2][0];
    expect(maxStopsUpdater(DEFAULT_SEARCH_PARAMS)).toEqual(
      expect.objectContaining({ max_stops: '1' })
    );
  });

  it('applies filter_smart decision by replacing flights with flights_output', async () => {
    const smartFlights = [SAMPLE_FLIGHTS[0]];
    postWithRegionalFailover.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        results: {
          agent_decision: 'filter_smart',
          flights_output: smartFlights,
          agent_response: 'Air France has the best in-flight Wi-Fi.',
        },
      }),
    });

    const { props } = renderChatWidget();
    sendMessage('flights with good wifi');

    expect(
      await screen.findByText('Air France has the best in-flight Wi-Fi.')
    ).toBeInTheDocument();
    expect(props.setFlights).toHaveBeenCalledWith(smartFlights);
    expect(props.setCurrentPage).toHaveBeenCalledWith(1);
  });

  it('applies inspiration decision by updating searchParams and triggering fetchFlights', async () => {
    postWithRegionalFailover.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        results: {
          agent_decision: 'inspiration',
          flights_search_output: {
            destination: 'Tokyo',
            departure_date: '2027-04-01',
            return_date: '2027-04-12',
          },
          agent_response: 'Try Tokyo in April for cherry blossoms!',
        },
      }),
    });

    const { props } = renderChatWidget();
    sendMessage('Inspire me for spring');

    expect(
      await screen.findByText('Try Tokyo in April for cherry blossoms!')
    ).toBeInTheDocument();

    const expectedUpdatedParams = {
      ...DEFAULT_SEARCH_PARAMS,
      destination: 'Tokyo',
      departure_date: '2027-04-01',
      return_date: '2027-04-12',
    };
    await waitFor(() => {
      expect(props.setSearchParams).toHaveBeenCalledWith(expectedUpdatedParams);
      expect(props.fetchFlights).toHaveBeenCalledWith(expectedUpdatedParams);
    });
  });

  it('handles HTTP errors, network rejections, and invalid responses gracefully', async () => {
    postWithRegionalFailover
      .mockResolvedValueOnce({ ok: false, status: 500 })
      .mockRejectedValueOnce(new Error('Request timed out'))
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ status: 'error' }),
      });

    renderChatWidget();

    sendMessage('test http error');
    expect(
      await screen.findByText(/Failed to connect to agent: Conversational agent error! status: 500/i)
    ).toBeInTheDocument();

    sendMessage('test network error');
    expect(
      await screen.findByText(/Failed to connect to agent: Request timed out/i)
    ).toBeInTheDocument();

    sendMessage('test invalid payload');
    expect(
      await screen.findByText(/Sorry, I received an invalid response format\./i)
    ).toBeInTheDocument();
  });
});
