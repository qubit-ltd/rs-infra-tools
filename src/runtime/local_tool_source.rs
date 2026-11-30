// =============================================================================
//    Copyright (c) 2025 - 2026 Haixing Hu.
//
//    SPDX-License-Identifier: Apache-2.0
//
//    Licensed under the Apache License, Version 2.0.
// =============================================================================

/// A validated project-local source checkout for one infrastructure tool.
pub(super) struct LocalToolSource {
    /// Canonical path to the registered Git checkout.
    pub(super) path: std::path::PathBuf,
    /// Exact Git commit selected by the project dependency table.
    pub(super) revision: String,
}
