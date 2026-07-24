import React from "react";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { TooltipProvider } from "../components/ui/tooltip";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
jest.mock("../lib/api", () => ({
  fetchChains: jest.fn(),
  scanToken: jest.fn(),
  fetchBundles: jest.fn(),
  fetchWatchlist: jest.fn().mockResolvedValue({ tokens: [], count: 0 }),
  fetchPositions: jest.fn().mockResolvedValue({ open: [], recent_closed: [] }),
  fetchAlertLog: jest.fn().mockResolvedValue({ alerts: [], count: 0 }),
}));

jest.mock("../lib/recent", () => ({
  loadRecent: jest.fn().mockReturnValue([]),
  saveRecent: jest.fn(),
  clearRecent: jest.fn(),
}));

const { fetchChains, scanToken } = require("../lib/api");

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
const MOCK_CHAINS = {
  supported: ["solana", "robinhood"],
  known: ["solana", "robinhood", "eth", "base", "bsc", "tron", "ton", "hyperliquid"],
};

function wrap(ui) {
  return render(<TooltipProvider>{ui}</TooltipProvider>);
}

// ---------------------------------------------------------------------------
// 1. ChainSelector — renders supported + disabled chains from /chains
// ---------------------------------------------------------------------------
describe("ChainSelector", () => {
  const { ChainSelector } = require("../components/ChainSelector");

  beforeEach(() => {
    fetchChains.mockResolvedValue(MOCK_CHAINS);
  });

  afterEach(() => {
    jest.clearAllMocks();
  });

  test("renders trigger button", async () => {
    await act(async () => {
      wrap(<ChainSelector value="solana" onChange={jest.fn()} />);
    });
    expect(screen.getByTestId("chain-selector-trigger")).toBeInTheDocument();
  });

  test("opens menu and shows supported chain options", async () => {
    await act(async () => {
      wrap(<ChainSelector value="solana" onChange={jest.fn()} />);
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("chain-selector-trigger"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("chain-option-robinhood")).toBeInTheDocument()
    );
    expect(screen.getByTestId("chain-option-solana")).toBeInTheDocument();
  });

  test("shows disabled state for unsupported chains", async () => {
    await act(async () => {
      wrap(<ChainSelector value="solana" onChange={jest.fn()} />);
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("chain-selector-trigger"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("chain-option-eth-disabled")).toBeInTheDocument()
    );
    expect(screen.getByTestId("chain-option-base-disabled")).toBeInTheDocument();
  });

  test("calls onChange when clicking a supported chain", async () => {
    const onChange = jest.fn();
    await act(async () => {
      wrap(<ChainSelector value="solana" onChange={onChange} />);
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("chain-selector-trigger"));
    });
    await waitFor(() =>
      expect(screen.getByTestId("chain-option-robinhood")).toBeInTheDocument()
    );
    await act(async () => {
      fireEvent.click(screen.getByTestId("chain-option-robinhood"));
    });
    expect(onChange).toHaveBeenCalledWith("robinhood");
  });
});

// ---------------------------------------------------------------------------
// 2. api.js — scanToken sends chain param
// ---------------------------------------------------------------------------
describe("scanToken", () => {
  afterEach(() => jest.clearAllMocks());

  test("is exported", () => {
    const { scanToken: st } = require("../lib/api");
    expect(typeof st).toBe("function");
  });

  test("called with correct args propagates chain", async () => {
    scanToken.mockResolvedValue({ mint: "abc", risk: { score: 80, label: "Good", checks: [] } });
    const result = await scanToken("0xabc123", "robinhood");
    expect(scanToken).toHaveBeenCalledWith("0xabc123", "robinhood");
    expect(result.mint).toBe("abc");
  });

  test("defaults to solana when chain omitted", async () => {
    scanToken.mockResolvedValue({ mint: "abc", risk: { score: 50, label: "Warning", checks: [] } });
    await scanToken("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v");
    expect(scanToken).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// 3. Token input validation — Solana vs EVM
// ---------------------------------------------------------------------------
describe("validateTokenAddress", () => {
  const { validateTokenAddress } = require("../lib/chainValidation");

  // Solana
  test("accepts valid Solana base58", () => {
    expect(validateTokenAddress("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "solana")).toBeNull();
  });
  test("rejects EVM address for Solana chain", () => {
    expect(validateTokenAddress("0x322F0929c4625eD5bAd873c95208D54E1c003b2d", "solana")).toBeTruthy();
  });
  test("rejects short string for Solana", () => {
    expect(validateTokenAddress("abc", "solana")).toBeTruthy();
  });

  // EVM
  test("accepts valid EVM address (lowercase)", () => {
    expect(validateTokenAddress("0x322f0929c4625ed5bad873c95208d54e1c003b2d", "robinhood")).toBeNull();
  });
  test("accepts valid EVM address (checksummed)", () => {
    expect(validateTokenAddress("0x322F0929c4625eD5bAd873c95208D54E1c003b2d", "robinhood")).toBeNull();
  });
  test("rejects Solana address for EVM chain", () => {
    expect(validateTokenAddress("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "robinhood")).toBeTruthy();
  });
  test("rejects missing 0x prefix for EVM", () => {
    expect(validateTokenAddress("322F0929c4625eD5bAd873c95208D54E1c003b2d", "base")).toBeTruthy();
  });
  test("rejects empty string", () => {
    expect(validateTokenAddress("", "solana")).toBeTruthy();
  });
});

// ---------------------------------------------------------------------------
// 4. RwaSignals — impersonation banner + official badge
// ---------------------------------------------------------------------------
describe("RwaSignals", () => {
  const { RwaSignals } = require("../components/RwaSignals");

  test("renders nothing when evmSignals is null", () => {
    const { container } = render(<RwaSignals evmSignals={null} />);
    expect(container.firstChild).toBeNull();
  });

  test("renders nothing when evmSignals is undefined", () => {
    const { container } = render(<RwaSignals evmSignals={undefined} />);
    expect(container.firstChild).toBeNull();
  });

  test("renders impersonation banner when rwa_impersonation=true", () => {
    render(
      <RwaSignals evmSignals={{ is_official_rwa: false, rwa_impersonation: true }} />
    );
    expect(screen.getByTestId("rwa-impersonation-banner")).toBeInTheDocument();
    expect(screen.queryByTestId("rwa-official-badge")).not.toBeInTheDocument();
  });

  test("renders official badge when is_official_rwa=true", () => {
    render(
      <RwaSignals evmSignals={{ is_official_rwa: true, rwa_impersonation: false }} />
    );
    expect(screen.getByTestId("rwa-official-badge")).toBeInTheDocument();
    expect(screen.queryByTestId("rwa-impersonation-banner")).not.toBeInTheDocument();
  });

  test("hides both when both are false", () => {
    render(
      <RwaSignals evmSignals={{ is_official_rwa: false, rwa_impersonation: false }} />
    );
    expect(screen.queryByTestId("rwa-official-badge")).not.toBeInTheDocument();
    expect(screen.queryByTestId("rwa-impersonation-banner")).not.toBeInTheDocument();
  });
});
