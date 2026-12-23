import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { DirectCompaniesSource } from "@/components/direct-companies-source";
import type { DirectCompanyDefinition } from "@/lib/direct-company-catalog";

const companies: DirectCompanyDefinition[] = [
  {
    id: "alpha",
    name: "Alpha Labs",
    careersUrl: "https://alpha.example/careers",
    logoSrc: "/company-logos/alpha.svg",
    logoAlt: "Alpha Labs logo",
  },
  {
    id: "beta",
    name: "Beta Systems",
    zurichGroup: "catalog",
    careersUrl: "https://jobs.beta.example",
    logoSrc: "/company-logos/beta.svg",
    logoAlt: "Beta Systems logo",
  },
  {
    id: "gamma",
    name: "Gamma AG",
    zurichGroup: "watch",
    careersUrl: "https://gamma.example/jobs",
    logoSrc: "/company-logos/gamma.svg",
    logoAlt: "Gamma AG logo",
  },
];

function DirectCompaniesHarness() {
  const [selectedCompanyIds, setSelectedCompanyIds] = useState<string[]>([]);
  return (
    <DirectCompaniesSource
      companies={companies}
      selectedCompanyIds={selectedCompanyIds}
      onSelectedCompanyIdsChange={setSelectedCompanyIds}
    />
  );
}

it("adds and clears Zürich employers without losing other selections", () => {
  render(<DirectCompaniesHarness />);
  const alpha = screen.getByRole("checkbox", { name: /Alpha Labs/ });
  fireEvent.click(alpha);
  fireEvent.click(screen.getByRole("button", { name: /Add Zürich group/ }));
  expect(screen.getByText("3/3 selected")).toBeInTheDocument();
  expect(screen.getByText("No Swiss openings at setup")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /Clear Zürich group/ }));
  expect(alpha).toBeChecked();
  expect(screen.getByText("1/3 selected")).toBeInTheDocument();
});

it("filters configured companies and supports selecting or clearing all", () => {
  render(<DirectCompaniesHarness />);

  const search = screen.getByPlaceholderText(
    "Search companies or career pages...",
  );
  fireEvent.change(search, { target: { value: "beta.example" } });
  expect(screen.getByText("Beta Systems")).toBeInTheDocument();
  expect(screen.queryByText("Alpha Labs")).toBeNull();
  expect(screen.queryByText("Gamma AG")).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Select all" }));
  expect(screen.getByText("3/3 selected")).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /Beta Systems/ })).toBeChecked();

  fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
  expect(screen.getByText("0/3 selected")).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: /Beta Systems/ })).not.toBeChecked();
});

it("searches the whole registry while progressively displaying large lists", () => {
  const catalog = Array.from({ length: 80 }, (_, index) => ({
    ...companies[0],
    id: String(index),
    name: `Company ${index}`,
  }));
  render(
    <DirectCompaniesSource
      companies={catalog}
      selectedCompanyIds={["79"]}
      onSelectedCompanyIdsChange={() => {}}
    />,
  );
  expect(screen.queryByText("Company 79")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Show more companies/ }));
  expect(screen.getByText("Company 79")).toBeInTheDocument();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "Company 79" } });
  expect(screen.getByRole("checkbox", { name: /Company 79/ })).toBeChecked();
  expect(screen.getAllByRole("checkbox")).toHaveLength(1);
});
