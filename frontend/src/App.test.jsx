/**
 * @fileoverview Component tests for the Flight Search Simulator (`App.jsx`).
 * Verifies default form rendering, user input handling, regional failover API
 * submission, loading and error states, itinerary rendering, and pagination.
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

import App from './App';
import { API_V1_PREFIX, postWithRegionalFailover } from './apiClient';

/**
 * Builds a sample flight itinerary fixture for rendering and pagination tests.
 *
 * @param {number} index - 1-based flight index used to generate distinct fields.
 * @param {object} [overrides={}] - Optional field overrides.
 * @returns {object} Flight itinerary object matching the backend schema.
 */
function makeFlight(index, overrides = {}) {
  return {
    airline: `Airline ${index}`,
    flight_number: `FL00${index}`,
    origin: 'CDG',
    destination: 'JFK',
    departure_date: '2027-03-10',
    departure_time: '10:00',
    arrival_time: '13:00',
    return_date: '2027-03-20',
    return_time: '18:00',
    return_arrival_time: '07:00+1',
    stops: index % 2,
    stopover_cities: index % 2 === 0 ? [] : ['LHR'],
    price: `${450 + index * 50} EUR`,
    ...overrides,
  };
}

describe('App', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders header, default search inputs, and empty state on initial mount', () => {
    const { container } = render(<App />);

    expect(screen.getByText(/Flights Search Simulator/i)).toBeInTheDocument();
    expect(container.querySelector('input[name="origin"]')).toHaveValue('Paris');
    expect(container.querySelector('input[name="destination"]')).toHaveValue('New York');
    expect(container.querySelector('input[name="departure_date"]')).toHaveValue('2027-03-10');
    expect(container.querySelector('input[name="return_date"]')).toHaveValue('2027-03-20');
    expect(container.querySelector('input[name="passengers"]')).toHaveValue(1);
    expect(screen.getByLabelText(/Direct Only/i)).not.toBeChecked();
    expect(screen.getByText(/No flights loaded yet\. Try searching!/i)).toBeInTheDocument();
  });

  it('updates form fields and submits the expected payload via postWithRegionalFailover', async () => {
    postWithRegionalFailover.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        results: [{ flights: [makeFlight(1, { stops: 0, stopover_cities: [] })] }],
      }),
    });

    const { container } = render(<App />);

    fireEvent.change(container.querySelector('input[name="origin"]'), {
      target: { name: 'origin', value: 'London' },
    });
    fireEvent.change(container.querySelector('input[name="destination"]'), {
      target: { name: 'destination', value: 'Tokyo' },
    });
    fireEvent.change(container.querySelector('input[name="passengers"]'), {
      target: { name: 'passengers', value: '2' },
    });
    fireEvent.click(screen.getByLabelText(/Direct Only/i));
    fireEvent.change(screen.getByPlaceholderText('e.g. 1000'), {
      target: { name: 'max_price', value: '900' },
    });
    fireEvent.change(screen.getByPlaceholderText('e.g. 1'), {
      target: { name: 'max_stops', value: '0' },
    });

    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    await waitFor(() => {
      expect(postWithRegionalFailover).toHaveBeenCalledTimes(1);
    });

    expect(postWithRegionalFailover).toHaveBeenCalledWith(
      expect.objectContaining({
        path: `${API_V1_PREFIX}/run-flights-search`,
        payload: {
          origin: 'London',
          destination: 'Tokyo',
          departure_date: '2027-03-10',
          return_date: '2027-03-20',
          passengers: 2,
          filters: {
            direct: true,
            max_price: 900,
            max_stops: 0,
          },
        },
      })
    );

    expect(await screen.findByText('Airline 1')).toBeInTheDocument();
    expect(screen.getByText('FL001')).toBeInTheDocument();
    expect(screen.getByText('Direct')).toBeInTheDocument();
    expect(screen.getByText('500 EUR')).toBeInTheDocument();
  });

  it('shows loading indicator while searching and renders returned itineraries', async () => {
    let resolveRequest;
    postWithRegionalFailover.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveRequest = resolve;
        })
    );

    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    expect(screen.getByText(/Analyzing flight paths\.\.\./i)).toBeInTheDocument();
    const searchingBtn = screen.getByRole('button', { name: /Searching\.\.\./i });
    expect(searchingBtn).toBeDisabled();

    resolveRequest({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        results: [
          {
            flights: [
              makeFlight(1, { stops: 1, stopover_cities: ['LHR'], price: '620 EUR' }),
            ],
          },
        ],
      }),
    });

    expect(await screen.findByText('Airline 1')).toBeInTheDocument();
    expect(screen.getByText('1 Stop')).toBeInTheDocument();
    expect(screen.getByText('LHR')).toBeInTheDocument();
    expect(screen.getByText('620 EUR')).toBeInTheDocument();
    expect(screen.queryByText(/Analyzing flight paths\.\.\./i)).not.toBeInTheDocument();
  });

  it('displays actionable error messages on HTTP error, network failure, and invalid payload', async () => {
    postWithRegionalFailover.mockResolvedValueOnce({
      ok: false,
      status: 503,
    });

    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    expect(
      await screen.findByText(/Failed to fetch flights: HTTP error! status: 503/i)
    ).toBeInTheDocument();

    postWithRegionalFailover.mockRejectedValueOnce(new Error('Network unavailable'));
    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    expect(
      await screen.findByText(/Failed to fetch flights: Network unavailable/i)
    ).toBeInTheDocument();

    postWithRegionalFailover.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({ status: 'error', results: [] }),
    });
    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    expect(
      await screen.findByText(/No flights found or invalid response format\./i)
    ).toBeInTheDocument();
  });

  it('paginates results 5 flights per page with working Next and Previous controls', async () => {
    const sevenFlights = Array.from({ length: 7 }, (_, idx) => makeFlight(idx + 1));
    postWithRegionalFailover.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        results: [{ flights: sevenFlights }],
      }),
    });

    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: /Search Flights/i }));

    expect(await screen.findByText('Airline 1')).toBeInTheDocument();
    expect(screen.getByText('Airline 5')).toBeInTheDocument();
    expect(screen.queryByText('Airline 6')).not.toBeInTheDocument();
    expect(screen.getByText('Page 1 of 2')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Previous' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Next' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    expect(screen.getByText('Airline 6')).toBeInTheDocument();
    expect(screen.getByText('Airline 7')).toBeInTheDocument();
    expect(screen.queryByText('Airline 1')).not.toBeInTheDocument();
    expect(screen.getByText('Page 2 of 2')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Previous' })).toBeEnabled();

    fireEvent.click(screen.getByRole('button', { name: 'Previous' }));

    expect(screen.getByText('Airline 1')).toBeInTheDocument();
    expect(screen.getByText('Page 1 of 2')).toBeInTheDocument();
  });
});
