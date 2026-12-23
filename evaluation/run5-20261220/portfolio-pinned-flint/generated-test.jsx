import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import Header from "./page";

describe("Header navigation", () => {
  it("displays links to the portfolio sections", () => {
    render(<Header />);
    const nav = screen.getByRole("navigation");
    expect(nav).toBeInTheDocument();
    const sections = ["Experience", "Skills", "Hackathons", "Projects", "Contact"];
    sections.forEach((section) => {
      expect(screen.getByRole("button", { name: section })).toBeInTheDocument();
    });
  });
});
