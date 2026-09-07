"use client";

import { useMemo, useState } from "react";
import { Building2, Check, Search } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { DirectCompanyDefinition } from "@/lib/direct-company-catalog";

const pageSize = 48;

type DirectCompaniesSourceProps = {
  companies: readonly DirectCompanyDefinition[];
  selectedCompanyIds: string[];
  onSelectedCompanyIdsChange: (companyIds: string[]) => void;
};

export function DirectCompaniesSource({
  companies,
  selectedCompanyIds,
  onSelectedCompanyIdsChange,
}: DirectCompaniesSourceProps) {
  const [query, setQuery] = useState("");
  const [visibleCount, setVisibleCount] = useState(pageSize);
  const selectedIds = useMemo(
    () => new Set(selectedCompanyIds),
    [selectedCompanyIds],
  );
  const normalizedQuery = query.trim().toLocaleLowerCase();
  const filteredCompanies = useMemo(
    () =>
      companies.filter((company) =>
        `${company.name} ${company.careersUrl}`
          .toLocaleLowerCase()
          .includes(normalizedQuery),
      ),
    [companies, normalizedQuery],
  );
  const allSelected =
    companies.length > 0 &&
    companies.every((company) => selectedIds.has(company.id));
  const selectedConfiguredCount = companies.filter((company) =>
    selectedIds.has(company.id),
  ).length;
  const zurichIds = companies
    .filter((company) => company.zurichGroup)
    .map((company) => company.id);
  const zurichSelected = zurichIds.every((id) => selectedIds.has(id));

  function showMore() {
    setVisibleCount((count) => Math.min(count + pageSize, filteredCompanies.length));
  }

  function toggleCompany(companyId: string) {
    onSelectedCompanyIdsChange(
      selectedIds.has(companyId)
        ? selectedCompanyIds.filter((id) => id !== companyId)
        : [...selectedCompanyIds, companyId],
    );
  }

  return (
    <div className="min-w-0 rounded-md border border-[#fa5d00]/40 bg-[#fa5d00]/[0.055] p-3">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 gap-3">
          <div className="grid h-9 w-9 shrink-0 place-items-center rounded-md bg-[#fa5d00] text-foreground">
            <Building2 className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h4 className="text-sm font-bold text-foreground">Direct company pages</h4>
              <span className="rounded bg-[#fa5d00]/20 px-2 py-0.5 text-[10px] font-bold uppercase tracking-[0.06em] text-accent">
                {selectedConfiguredCount}/{companies.length} selected
              </span>
            </div>
            <p className="mt-1 text-xs font-medium leading-5 text-muted">
              Choose the configured companies whose official career pages you want to monitor.
            </p>
          </div>
        </div>
        <Button
          type="button"
          variant="ghost"
          className="h-8 shrink-0 rounded-md border border-[#fa5d00]/45 bg-[#fa5d00]/10 px-3 text-xs font-bold text-foreground hover:bg-[#fa5d00]/20"
          disabled={companies.length === 0}
          onClick={() =>
            onSelectedCompanyIdsChange(
              allSelected ? [] : companies.map((company) => company.id),
            )
          }
        >
          <Check className="h-3.5 w-3.5" />
          {allSelected ? "Clear all" : "Select all"}
        </Button>
      </div>

      {zurichIds.length > 0 && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="ghost"
            className="h-8 rounded-md border border-[#fa5d00]/45 px-3 text-xs font-bold"
            onClick={() =>
              onSelectedCompanyIdsChange(
                zurichSelected
                  ? selectedCompanyIds.filter((id) => !zurichIds.includes(id))
                  : Array.from(new Set([...selectedCompanyIds, ...zurichIds])),
              )
            }
          >
            {zurichSelected ? "Clear Zürich group" : "Add Zürich group"} ({zurichIds.length})
          </Button>
          <span className="text-xs text-muted">
            Use the canton filter to narrow vacancies to Zürich.
          </span>
        </div>
      )}

      <label className="relative mt-3 block">
        <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted" />
        <input
          type="search"
          value={query}
          onChange={(event) => {
            setQuery(event.target.value);
            setVisibleCount(pageSize);
          }}
          placeholder="Search companies or career pages..."
          className="h-9 w-full rounded-md border border-border bg-white pl-9 pr-3 text-sm font-semibold text-foreground outline-none placeholder:text-muted/65 focus:border-[#fa5d00]/80"
        />
      </label>

      {companies.length === 0 ? (
        <div className="mt-3 rounded-md border border-dashed border-border bg-[#ffffff]/55 px-4 py-6 text-center">
          <p className="text-sm font-bold text-[#1d1e1c]">Company catalog is empty</p>
          <p className="mt-1 text-xs font-medium leading-5 text-muted">
            Companies will appear here after they are added to the catalog with their parsers.
          </p>
        </div>
      ) : filteredCompanies.length === 0 ? (
        <div className="mt-3 rounded-md border border-dashed border-border bg-[#ffffff]/55 px-4 py-6 text-center">
          <p className="text-sm font-bold text-[#1d1e1c]">No companies found</p>
          <p className="mt-1 text-xs font-medium text-muted">Try another name or domain.</p>
        </div>
      ) : (
        <div
          key={normalizedQuery}
          className="job-scroll mt-3 grid w-full min-w-0 max-h-56 gap-2 overflow-x-hidden overflow-y-auto pr-1 2xl:max-h-64"
          onScroll={(event) => {
            const list = event.currentTarget;
            if (
              visibleCount < filteredCompanies.length &&
              list.scrollTop + list.clientHeight >= list.scrollHeight - 144
            ) {
              showMore();
            }
          }}
        >
          {filteredCompanies.slice(0, visibleCount).map((company) => {
            const selected = selectedIds.has(company.id);
            return (
              <label
                key={company.id}
                className={cn(
                  "flex w-full min-w-0 cursor-pointer items-center gap-3 rounded-md border px-3 py-2.5 transition",
                  selected
                    ? "border-[#fa5d00]/70 bg-[#fa5d00]/12"
                    : "border-border bg-[#ffffff]/80 hover:border-[#c0bbb6] hover:bg-[#fff3e8]",
                )}
              >
                <input
                  type="checkbox"
                  checked={selected}
                  onChange={() => toggleCompany(company.id)}
                  className="h-4 w-4 shrink-0 accent-[#fa5d00]"
                />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-bold text-foreground">
                    {company.name}
                  </span>
                  {company.zurichGroup === "watch" && (
                    <span className="block text-xs text-muted">
                      No Swiss openings at setup
                    </span>
                  )}
                  <span className="mt-0.5 block truncate text-xs font-medium text-muted">
                    {company.careersUrl}
                  </span>
                </span>
              </label>
            );
          })}
          {filteredCompanies.length > visibleCount && (
            <Button type="button" variant="ghost" onClick={showMore}>
              Show more companies ({filteredCompanies.length - visibleCount} left)
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
