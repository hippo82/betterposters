import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// React's `act` (used directly in the fake-timer tests) refuses to flush
// updates unless the environment opts in; Testing Library does not set this
// for us when a test imports `act` from react itself.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

afterEach(() => {
  cleanup();
});
