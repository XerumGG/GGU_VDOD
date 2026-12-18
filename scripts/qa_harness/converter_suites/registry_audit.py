"""Registry audit suite: verifies all 14 FormatCategory enums, counts inputs/outputs, flags orphaned/broken entries."""

from __future__ import annotations

import time

from ..core import ensure_src_on_path
from . import (
    BaseConverterQASuite,
    ConverterQACase,
    ConverterQACaseResult,
    ConverterQAContext,
    register_converter_suite,
)

ensure_src_on_path()

from ggu_vdod.converter.engine import UniversalConverter, build_universal_converter
from ggu_vdod.converter.handlers import discover_handlers
from ggu_vdod.converter.models import FormatCategory
from ggu_vdod.converter.registry import get_default_registry


@register_converter_suite(
    "registry",
    "Audits all 14 FormatCategory enums, counts inputs/outputs, and flags orphaned/broken registry entries.",
    order=10,
)
class RegistryAuditSuite(BaseConverterQASuite):
    """Static and graph audit across the entire 583-extension FormatRegistry."""

    def get_cases(self, ctx: ConverterQAContext) -> list[ConverterQACase]:
        cases: list[ConverterQACase] = [
            ConverterQACase(
                case_id="registry_14_categories",
                category="Registry",
                pass_kind="audit",
                src_ext="registry",
                dst_ext="categories",
                fn=self._check_categories,
                description="Verify all 14 FormatCategory enums are populated in FormatRegistry",
            ),
            ConverterQACase(
                case_id="registry_metadata_and_aliases",
                category="Registry",
                pass_kind="audit",
                src_ext="registry",
                dst_ext="aliases",
                fn=self._check_metadata_and_aliases,
                description="Verify every FileFormat has valid metadata and aliases resolve cleanly",
            ),
            ConverterQACase(
                case_id="registry_unregistered_edge_endpoints",
                category="Registry",
                pass_kind="audit",
                src_ext="graph",
                dst_ext="registry",
                fn=self._check_edge_endpoints,
                description="Verify no handler emits edges for unregistered extensions",
            ),
            ConverterQACase(
                case_id="registry_handler_availability",
                category="Registry",
                pass_kind="audit",
                src_ext="handlers",
                dst_ext="status",
                fn=self._check_handlers,
                description="Audit all FormatHandler plugins and optional backend availability",
            ),
        ]

        for cat in FormatCategory:
            slug = cat.value.lower().replace(" ", "_")
            cases.append(
                ConverterQACase(
                    case_id=f"registry_category_{slug}",
                    category=cat.value,
                    pass_kind="audit",
                    src_ext=slug,
                    dst_ext="coverage",
                    fn=lambda run_ctx, _cat=cat: self._audit_category(run_ctx, _cat),
                    description=f"Audit input/output/orphan counts for FormatCategory.{cat.name}",
                )
            )
        return cases

    @staticmethod
    def _get_converter() -> UniversalConverter:
        return build_universal_converter()

    def _check_categories(self, ctx: ConverterQAContext) -> ConverterQACaseResult:
        started = time.monotonic()
        reg = get_default_registry()
        all_fmts = reg.all_formats()
        counts = {cat.value: len(reg.by_category(cat)) for cat in FormatCategory}
        empty_cats = [name for name, cnt in counts.items() if cnt == 0]
        if len(counts) != 14 or empty_cats:
            return ConverterQACaseResult(
                case_id="registry_14_categories",
                suite=self.name,
                category="Registry",
                pass_kind="audit",
                src_ext="registry",
                dst_ext="categories",
                status="FAIL",
                elapsed_sec=round(time.monotonic() - started, 3),
                error=f"Expected 14 populated FormatCategory enums, empty={empty_cats}",
                details={"counts": counts, "total": len(all_fmts)},
            )
        return ConverterQACaseResult(
            case_id="registry_14_categories",
            suite=self.name,
            category="Registry",
            pass_kind="audit",
            src_ext="registry",
            dst_ext="categories",
            status="PASS",
            elapsed_sec=round(time.monotonic() - started, 3),
            verifier="registry_audit",
            summary=f"14 categories, {len(all_fmts)} unique extensions",
            details={"counts": counts, "total": len(all_fmts)},
        )

    def _check_metadata_and_aliases(self, ctx: ConverterQAContext) -> ConverterQACaseResult:
        started = time.monotonic()
        reg = get_default_registry()
        broken: list[str] = []
        alias_errors: list[str] = []

        for fmt in reg.all_formats():
            if not fmt.ext or not fmt.name or not fmt.mime:
                broken.append(f"{fmt.ext!r}: missing ext/name/mime")
            for alias in fmt.aliases:
                resolved = reg.resolve_alias(alias)
                if resolved != fmt.ext:
                    alias_errors.append(f"{alias!r} -> {resolved!r} (expected {fmt.ext!r})")

        if broken or alias_errors:
            return ConverterQACaseResult(
                case_id="registry_metadata_and_aliases",
                suite=self.name,
                category="Registry",
                pass_kind="audit",
                src_ext="registry",
                dst_ext="aliases",
                status="FAIL",
                elapsed_sec=round(time.monotonic() - started, 3),
                error=f"Broken entries={broken[:5]} alias_errors={alias_errors[:5]}",
                details={"broken": broken, "alias_errors": alias_errors},
            )

        return ConverterQACaseResult(
            case_id="registry_metadata_and_aliases",
            suite=self.name,
            category="Registry",
            pass_kind="audit",
            src_ext="registry",
            dst_ext="aliases",
            status="PASS",
            elapsed_sec=round(time.monotonic() - started, 3),
            verifier="registry_audit",
            summary=f"{len(reg)} valid FileFormat entries, all aliases clean",
        )

    def _check_edge_endpoints(self, ctx: ConverterQAContext) -> ConverterQACaseResult:
        started = time.monotonic()
        uc = self._get_converter()
        reg_exts = set(uc.registry.all_extensions())
        all_edges = uc.graph.all_edges()
        missing_src = sorted({e.src for e in all_edges if e.src not in reg_exts})
        missing_dst = sorted({e.dst for e in all_edges if e.dst not in reg_exts})

        if missing_src or missing_dst:
            return ConverterQACaseResult(
                case_id="registry_unregistered_edge_endpoints",
                suite=self.name,
                category="Registry",
                pass_kind="audit",
                src_ext="graph",
                dst_ext="registry",
                status="FAIL",
                elapsed_sec=round(time.monotonic() - started, 3),
                error=f"Unregistered edge endpoints: src={missing_src}, dst={missing_dst}",
                details={"missing_src": missing_src, "missing_dst": missing_dst, "total_edges": len(all_edges)},
            )

        return ConverterQACaseResult(
            case_id="registry_unregistered_edge_endpoints",
            suite=self.name,
            category="Registry",
            pass_kind="audit",
            src_ext="graph",
            dst_ext="registry",
            status="PASS",
            elapsed_sec=round(time.monotonic() - started, 3),
            verifier="registry_audit",
            summary=f"{len(all_edges)} edges, 0 unregistered endpoints",
            details={"total_edges": len(all_edges)},
        )

    def _check_handlers(self, ctx: ConverterQAContext) -> ConverterQACaseResult:
        started = time.monotonic()
        handlers = discover_handlers(only_available=False)
        status_map: dict[str, bool] = {h.id: bool(h.is_available()) for h in handlers}
        unavailable = [hid for hid, avail in status_map.items() if not avail]
        return ConverterQACaseResult(
            case_id="registry_handler_availability",
            suite=self.name,
            category="Registry",
            pass_kind="audit",
            src_ext="handlers",
            dst_ext="status",
            status="PASS",
            elapsed_sec=round(time.monotonic() - started, 3),
            verifier="registry_audit",
            summary=f"{len(handlers) - len(unavailable)}/{len(handlers)} handlers available",
            details={"handlers": status_map, "unavailable": unavailable},
        )

    def _audit_category(self, ctx: ConverterQAContext, category: FormatCategory) -> ConverterQACaseResult:
        started = time.monotonic()
        uc = self._get_converter()
        reg = uc.registry
        fmts = reg.by_category(category)
        exts = [f.ext for f in fmts]

        input_decoders = sorted(
            e for e in exts if any(not edge.is_wrapper and edge.dst != e for edge in uc.graph.edges_from(e))
        )
        all_edges = uc.graph.all_edges()
        rev_non_wrap = {edge.dst for edge in all_edges if not edge.is_wrapper and edge.src != edge.dst}
        output_encoders = sorted(e for e in exts if e in rev_non_wrap)
        orphaned = sorted(e for e in exts if e not in set(input_decoders) and e not in set(output_encoders))
        fixtures_ready = sum(1 for e in exts if ctx.fixture_entry(e) is not None)

        slug = category.value.lower().replace(" ", "_")
        return ConverterQACaseResult(
            case_id=f"registry_category_{slug}",
            suite=self.name,
            category=category.value,
            pass_kind="audit",
            src_ext=slug,
            dst_ext="coverage",
            status="PASS",
            elapsed_sec=round(time.monotonic() - started, 3),
            verifier="registry_audit",
            summary=(
                f"total={len(exts)} fixtures={fixtures_ready} "
                f"decoders={len(input_decoders)} encoders={len(output_encoders)} orphaned={len(orphaned)}"
            ),
            details={
                "total_exts": len(exts),
                "fixtures_ready": fixtures_ready,
                "input_decoders": input_decoders,
                "output_encoders": output_encoders,
                "orphaned": orphaned,
            },
        )


__all__ = ["RegistryAuditSuite"]
