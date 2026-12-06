# Whitelist for Vulture dead code analyzer.
#
# Keeps only genuinely used symbols that Vulture cannot trace statically:
#   1. UNO callback/listener methods and pyuno interface implementations
#   2. Registry-registered tools and tool-schema fields
#   3. Dynamic dispatch functions and ServiceRegistry names
#   4. Test hooks, test fixtures, and code called only by tests
#
# Rule: Do not delete code or tests; skip writeragent_api.py.


class _WhitelistMock:
    """Mock object that dynamically resolves any attribute access safely."""

    def __getattr__(self, name: str) -> "_WhitelistMock":
        return self


_ = _mock = _WhitelistMock()


# =============================================================================
# 1. UNO Callbacks, Listeners, and pyuno Interface Implementations
#
# Methods invoked directly by LibreOffice C++ runtime through PyUNO event
# listener and dispatch interfaces. Vulture cannot trace these callers
# because the invocations originate outside the Python codebase.
# =============================================================================
_.actionPerformed  # method: plugin/calc/python/cell_editor_ui.py
_.activeSpreadsheetChanged  # method: plugin/framework/uno_listeners.py
_.addLinguServiceEventListener  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.addStatusListener  # method: plugin/main.py
_.createAccessible  # method: plugin/chatbot/panel_factory.py
_.createUIElement  # method: plugin/chatbot/panel_factory.py
_.detect  # method: plugin/notebook/import_filter.py
_.doProofreading  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.documentEventOccured  # method: plugin/doc/document_helpers.py
_.elementInserted  # method: plugin/framework/uno_listeners.py
_.elementRemoved  # method: plugin/framework/uno_listeners.py
_.elementReplaced  # method: plugin/framework/uno_listeners.py
_.focusGained  # method: plugin/framework/uno_listeners.py
_.focusLost  # method: plugin/framework/uno_listeners.py
_.getArgumentDescription  # method: plugin/calc/addin_common.py
_.getDisplayCategoryName  # method: plugin/calc/addin_common.py
_.getDisplayFunctionName  # method: plugin/calc/addin_common.py
_.getFunctionDescription  # method: plugin/calc/addin_common.py
_.getHeightForWidth  # method: plugin/chatbot/panel_factory.py
_.getLocale  # method: plugin/calc/addin_common.py
_.getLocales  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.getProgrammaticCategoryName  # method: plugin/calc/addin_common.py
_.getProgrammaticFunctionName  # method: plugin/calc/addin_common.py
_.getRealInterface  # method: plugin/chatbot/panel_factory.py
_.getServiceDisplayName  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.getTransferData  # method: plugin/chatbot/dialogs.py
_.getTransferDataFlavors  # method: plugin/chatbot/dialogs.py
_.getWindow  # method: plugin/chatbot/panel_factory.py
_.hasLocale  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.ignoreRule  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.isDataFlavorSupported  # method: plugin/chatbot/dialogs.py
_.isSpellChecker  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.itemStateChanged  # method: plugin/calc/python/cell_editor_ui.py
_.keyPressed  # method: plugin/chatbot/slash_popup.py
_.keyReleased  # method: plugin/chatbot/slash_popup.py
_.mouseEntered  # method: plugin/calc/navigation.py
_.mouseExited  # method: plugin/calc/navigation.py
_.mousePressed  # method: plugin/calc/navigation.py
_.mouseReleased  # method: plugin/calc/navigation.py
_.notifyContextMenuExecute  # method: plugin/calc/python/editor_context_menu.py
_.queryDispatches  # method: plugin/main.py
_.queryTermination  # method: plugin/main.py
_.removeLinguServiceEventListener  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.removeStatusListener  # method: plugin/main.py
_.resetIgnoreRules  # method: plugin/writer/locale/ai_grammar_proofreader.py
_.setLocale  # method: plugin/calc/addin_common.py
_.setTargetDocument  # method: plugin/notebook/import_filter.py
_.textChanged  # method: plugin/calc/python/cell_editor_ui.py
_.trigger  # method: plugin/main.py
_.windowActivated  # method: plugin/framework/uno_listeners.py
_.windowClosed  # method: plugin/framework/uno_listeners.py
_.windowClosing  # method: plugin/framework/uno_listeners.py
_.windowDeactivated  # method: plugin/framework/uno_listeners.py
_.windowHidden  # method: plugin/framework/uno_listeners.py
_.windowMinimized  # method: plugin/framework/uno_listeners.py
_.windowMoved  # method: plugin/framework/uno_listeners.py
_.windowNormalized  # method: plugin/framework/uno_listeners.py
_.windowOpened  # method: plugin/framework/uno_listeners.py
_.windowResized  # method: plugin/framework/uno_listeners.py
_.windowShown  # method: plugin/framework/uno_listeners.py

# =============================================================================
# 2. Registry-Registered Tools and Tool Schemas
#
# Tool classes (ToolBase subclasses) discovered dynamically by package
# auto-discovery / tool registries, and tool schema fields/flags inspected
# via reflection during LLM dispatch. Vulture cannot trace reflective tool
# invocation from static Python ASTs.
# =============================================================================
_.AddCellComment  # class: plugin/calc/comments.py
_.AddComment  # class: plugin/writer/specialized/comments.py
_.AddConditionalFormat  # class: plugin/calc/conditional.py
_.AddSlide  # class: plugin/draw/pages.py
_.AdvancedSearch  # class: plugin/writer/search.py
_.AlignShapes  # class: plugin/draw/shapes.py
_.AnalyzeDataTool  # class: plugin/calc/analysis.py
_.ApplyDesign  # class: plugin/draw/designs.py
_.ApplyDocumentContent  # class: plugin/writer/apply_document_content.py
_.ApplyPptMasterNativeEnhance  # class: plugin/ppt_master/tools.py
_.ApplyPptMasterTemplateFill  # class: plugin/ppt_master/tools.py
_.ApplySheetFilter  # class: plugin/calc/sheet_filter.py
_.ApplyStyle  # class: plugin/writer/style_apply.py
_.BookmarkCleanup  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkCreate  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkDelete  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkGet  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkList  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkRename  # class: plugin/writer/specialized/bookmarks.py
_.BookmarkResolve  # class: plugin/writer/specialized/bookmarks.py
_.BrainstormResearchWeb  # class: plugin/chatbot/brainstorming.py
_.BrainstormingSessionTool  # class: plugin/chatbot/brainstorming.py
_.ClearSheetFilter  # class: plugin/calc/sheet_filter.py
_.CloneHeadingBlock  # class: plugin/writer/structural.py
_.Command  # attribute: plugin/writer/specialized/mail_merge.py
_.CommandType  # attribute: plugin/writer/specialized/mail_merge.py
_.CommentCheckStop  # class: plugin/writer/specialized/comments.py
_.CommentDelete  # class: plugin/writer/specialized/comments.py
_.CommentList  # class: plugin/writer/specialized/comments.py
_.CommentResolve  # class: plugin/writer/specialized/comments.py
_.CommentScanTasks  # class: plugin/writer/specialized/comments.py
_.CommentWorkflowGet  # class: plugin/writer/specialized/comments.py
_.CommentWorkflowSet  # class: plugin/writer/specialized/comments.py
_.Constraints  # attribute: plugin/calc/analysis.py
_.CreateDiagram  # class: plugin/draw/shapes.py
_.CreatePivotTable  # class: plugin/calc/pivot.py
_.CreateSheet  # class: plugin/calc/sheets.py
_.DataSourceName  # attribute: plugin/writer/specialized/mail_merge.py
_.DeepResearchSessionTool  # class: plugin/chatbot/deep_research_session.py
_.DeepResearchWebTool  # class: plugin/chatbot/deep_research_session.py
_.DelegateReadDocument  # class: plugin/doc/document_research_specialized.py
_.DelegateToSubagent  # class: plugin/doc/specialized_base.py
_.DelegateToSpecializedDraw  # class: plugin/draw/specialized.py
_.DelegateToSpecializedWriter  # class: plugin/writer/specialized_base.py
_.DelegateToolDomains  # class: plugin/doc/python_domain_specialized.py
_.DeleteCellComment  # class: plugin/calc/comments.py
_.DeleteSheet  # class: plugin/calc/sheets.py
_.DeleteSlide  # class: plugin/draw/pages.py
_.DeleteStructure  # class: plugin/calc/cells.py
_.InsertStructure  # class: plugin/calc/cells.py
_.SheetCopy  # class: plugin/calc/sheets.py
_.SheetMove  # class: plugin/calc/sheets.py
_.SheetHide  # class: plugin/calc/sheets.py
_.DetectErrors  # class: plugin/calc/errors.py
_.DistributeShapes  # class: plugin/draw/shapes.py
_.DocumentURL  # attribute: plugin/writer/specialized/mail_merge.py
_.DuplicateSlide  # class: plugin/draw/pages.py
_.EmbeddedEdit  # class: plugin/writer/specialized/embedded.py
_.EmbeddedInsert  # class: plugin/writer/specialized/embedded.py
_.EvaluateFormula  # class: plugin/calc/formulas.py
_.ExportPresentationProject  # class: plugin/ppt_master/tools.py
_.FieldsDelete  # class: plugin/writer/specialized/fields.py
_.FieldsInsert  # class: plugin/writer/specialized/fields.py
_.FieldsList  # class: plugin/writer/specialized/fields.py
_.FieldsUpdateAll  # class: plugin/writer/specialized/fields.py
_.FileNameFromColumn  # attribute: plugin/writer/specialized/mail_merge.py
_.FileNamePrefix  # attribute: plugin/writer/specialized/mail_merge.py
_.FillDrawFields  # class: plugin/draw/field_fill.py
_.FindTools  # class: plugin/doc/find_tools_tool.py
_.FootnotesDelete  # class: plugin/writer/specialized/footnotes.py
_.FootnotesEdit  # class: plugin/writer/specialized/footnotes.py
_.FootnotesInsert  # class: plugin/writer/specialized/footnotes.py
_.FootnotesList  # class: plugin/writer/specialized/footnotes.py
_.FootnotesSettingsGet  # class: plugin/writer/specialized/footnotes.py
_.FootnotesSettingsUpdate  # class: plugin/writer/specialized/footnotes.py
_.ForecastDataTool  # class: plugin/calc/forecast.py
_.FormCreate  # class: plugin/writer/specialized/forms.py
_.FormDeleteControl  # class: plugin/writer/specialized/forms.py
_.FormEditControl  # class: plugin/writer/specialized/forms.py
_.FormGenerate  # class: plugin/writer/specialized/forms.py
_.FormListControls  # class: plugin/writer/specialized/forms.py
_.FrameGetInfo  # class: plugin/writer/specialized/textframes.py
_.FrameList  # class: plugin/writer/specialized/textframes.py
_.FrameSetProperties  # class: plugin/writer/specialized/textframes.py
_.GetDocumentContent  # class: plugin/writer/get_document_content.py
_.GetDocumentTree  # class: plugin/writer/outline.py
_.GetDrawTree  # class: plugin/draw/tree.py
_.GetGuidance  # class: plugin/doc/document_research_tools.py
_.GetHeadersFooters  # class: plugin/draw/headers_footers.py
_.GetImage  # class: plugin/writer/get_image.py
_.GetIndexStats  # class: plugin/writer/search.py
_.GetPageObjects  # class: plugin/writer/structural.py
_.GetPlaceholderText  # class: plugin/draw/placeholders.py
_.GetPresentationInfo  # class: plugin/draw/pages.py
_.GetSheetFilter  # class: plugin/calc/sheet_filter.py
_.GetSheetSummary  # class: plugin/calc/sheets.py
_.GetSlideLayout  # class: plugin/draw/transitions.py
_.GetSlideMaster  # class: plugin/draw/masters.py
_.GetSlideTransition  # class: plugin/draw/transitions.py
_.GetSpeakerNotes  # class: plugin/draw/notes.py
_.GoalSeekTool  # class: plugin/calc/analysis.py
_.GrepNearbyFiles  # class: plugin/doc/document_research_grep_tool.py
_.ImageCropAndHighlight  # class: plugin/writer/images/images.py
_.ImageDelete  # class: plugin/writer/images/images.py
_.ImageDownload  # class: plugin/writer/images/images.py
_.ImageGenerate  # class: plugin/writer/images/images.py
_.ImageGetInfo  # class: plugin/writer/images/images.py
_.ImageInsert  # class: plugin/writer/images/images.py
_.ImageList  # class: plugin/writer/images/images.py
_.ImageListNearbyFiles  # class: plugin/writer/images/images.py
_.ImageReplace  # class: plugin/writer/images/images.py
_.ImageSetProperties  # class: plugin/writer/images/images.py
_.IndexesAddMark  # class: plugin/writer/specialized/indexes.py
_.IndexesCreate  # class: plugin/writer/specialized/indexes.py
_.IndexesDeleteTocEntry  # class: plugin/writer/specialized/indexes.py
_.IndexesInsertTocEntry  # class: plugin/writer/specialized/indexes.py
_.IndexesList  # class: plugin/writer/specialized/indexes.py
_.IndexesListCites  # class: plugin/writer/specialized/indexes.py
_.IndexesListTocEntries  # class: plugin/writer/specialized/indexes.py
_.IndexesRefreshTocEntry  # class: plugin/writer/specialized/indexes.py
_.IndexesUpdateAll  # class: plugin/writer/specialized/indexes.py
_.InsertCellHtml  # class: plugin/calc/cells.py
_.InsertField  # class: plugin/writer/specialized/mail_merge.py
_.InsertMathDraw  # class: plugin/draw/math_insert.py
_.LibrarianOnboardingTool  # class: plugin/chatbot/librarian.py
_.ListCalcFunctions  # class: plugin/calc/formulas.py
_.ListCellComments  # class: plugin/calc/comments.py
_.ListPageComments  # class: plugin/draw/comments.py
_.AddPageComment  # class: plugin/draw/comments.py
_.DeletePageComment  # class: plugin/draw/comments.py
_.ListConditionalFormats  # class: plugin/calc/conditional.py
_.ListDataSources  # class: plugin/writer/specialized/mail_merge.py
_.ListDesigns  # class: plugin/draw/designs.py
_.ListFields  # class: plugin/writer/specialized/mail_merge.py
_.ListMasterSlides  # class: plugin/draw/masters.py
_.ListNearbyFiles  # class: plugin/doc/document_research_tools.py
_.ListOpenDocuments  # class: plugin/doc/document_research_tools.py
_.DocumentPropertiesGet  # class: plugin/doc/document_research_tools.py
_.DocumentPropertiesSet  # class: plugin/doc/document_research_tools.py
_.ListPages  # class: plugin/draw/pages.py
_.ListPivotTables  # class: plugin/calc/pivot.py
_.ListPlaceholders  # class: plugin/draw/placeholders.py
_.ListSheets  # class: plugin/calc/sheets.py
_.ManageTableStructure  # class: plugin/writer/specialized/tables.py
_.ManageTrackedChanges  # class: plugin/writer/tracking.py
_.Maximize  # attribute: plugin/calc/analysis.py
_.MergeCells  # class: plugin/calc/cells.py
_.MoveSlide  # class: plugin/draw/pages.py
_.NamedRangeAdd  # class: plugin/calc/named_ranges.py
_.NamedRangeCreateFromTitles  # class: plugin/calc/named_ranges.py
_.NamedRangeDelete  # class: plugin/calc/named_ranges.py
_.NamedRangeEdit  # class: plugin/calc/named_ranges.py
_.NamedRangeGetInfo  # class: plugin/calc/named_ranges.py
_.NamedRangeList  # class: plugin/calc/named_ranges.py
_.NavGotoPage  # class: plugin/writer/structural.py
_.NavHeading  # class: plugin/writer/navigation.py
_.NavHeadingChildren  # class: plugin/writer/navigation.py
_.NavSurroundings  # class: plugin/writer/navigation.py
_.Objective  # attribute: plugin/calc/analysis.py
_.OptimizeDataTool  # class: plugin/calc/optimize.py
_.OutputType  # attribute: plugin/writer/specialized/mail_merge.py
_.OutputURL  # attribute: plugin/writer/specialized/mail_merge.py
_.PageGetColumns  # class: plugin/writer/page.py
_.PageGetHeaderFooterText  # class: plugin/writer/page.py
_.PageGetStyleProperties  # class: plugin/writer/page.py
_.PageGetWatermark  # class: plugin/writer/watermark.py
_.PageInsertBreak  # class: plugin/writer/page.py
_.PageReplaceHeaderFooterText  # class: plugin/writer/page.py
_.PageSetColumns  # class: plugin/writer/page.py
_.PageSetHeaderFooterText  # class: plugin/writer/page.py
_.PageSetStyleProperties  # class: plugin/writer/page.py
_.PageSetWatermark  # class: plugin/writer/watermark.py
_.PlotDataTool  # class: plugin/calc/viz.py
_.ProtectSheet  # class: plugin/calc/sheets.py
_.QueryFolderSqlTool  # class: plugin/calc/duckdb_tools.py
_.ReadCellRange  # class: plugin/calc/cells.py
_.ReadSlideText  # class: plugin/draw/pages.py
_.SearchSlides  # class: plugin/draw/pages.py
_.Redo  # class: plugin/doc/undo.py
_.RefreshPivotTable  # class: plugin/calc/pivot.py
_.RegisterDataSource  # class: plugin/writer/specialized/mail_merge.py
_.RemoveConditionalFormats  # class: plugin/calc/conditional.py
_.RenameSheet  # class: plugin/calc/sheets.py
_.RenameSlide  # class: plugin/draw/pages.py
_.ReplaceInSpreadsheet  # class: plugin/calc/search.py
_.RunMerge  # class: plugin/writer/specialized/mail_merge.py
_.RunVenvPythonScript  # class: plugin/calc/python/venv.py
_.SaveAsSingleFile  # attribute: plugin/writer/specialized/mail_merge.py
_.SaveDesignSpec  # class: plugin/chatbot/brainstorming.py
_.SaveFilter  # attribute: plugin/writer/specialized/mail_merge.py
_.SearchInDocument  # class: plugin/writer/search.py
_.SearchInSpreadsheet  # class: plugin/calc/search.py
_.SearchNearbyFiles  # class: plugin/embeddings/document_research_fts_tool.py
_.SectionCreate  # class: plugin/writer/specialized/sections.py
_.SectionDelete  # class: plugin/writer/specialized/sections.py
_.SectionGetInfo  # class: plugin/writer/specialized/sections.py
_.SectionList  # class: plugin/writer/structural.py
_.SectionRead  # class: plugin/writer/structural.py
_.SectionRename  # class: plugin/writer/specialized/sections.py
_.SectionSetColumns  # class: plugin/writer/specialized/sections.py
_.SectionSetMargins  # class: plugin/writer/specialized/sections.py
_.SectionSetPassword  # class: plugin/writer/specialized/sections.py
_.SectionSetProtection  # class: plugin/writer/specialized/sections.py
_.SectionSetVisibility  # class: plugin/writer/specialized/sections.py
_.SendPeerResult  # class: plugin/doc/peer_message.py
_.SendPeerWork  # class: plugin/doc/peer_message.py
_.SetActivePage  # class: plugin/draw/pages.py
_.SetCellStyle  # class: plugin/calc/cells.py
_.SetHeadersFooters  # class: plugin/draw/headers_footers.py
_.SetPlaceholderText  # class: plugin/draw/placeholders.py
_.SetSelection  # class: plugin/writer/selection.py
_.SetSlideLayout  # class: plugin/draw/transitions.py
_.SetSlideMaster  # class: plugin/draw/masters.py
_.SetSlideTransition  # class: plugin/draw/transitions.py
_.SetSpeakerNotes  # class: plugin/draw/notes.py
_.SolverTool  # class: plugin/calc/analysis.py
_.SortRange  # class: plugin/calc/cells.py
_.SpecializedWorkflowFinished  # class: plugin/writer/specialized_base.py
_.StyleClone  # class: plugin/writer/styles.py
_.StyleCreate  # class: plugin/writer/styles.py
_.StyleGetInfo  # class: plugin/writer/styles.py
_.StyleImport  # class: plugin/writer/styles.py
_.StyleList  # class: plugin/writer/styles.py
_.StyleUpdate  # class: plugin/writer/styles.py
_.SwitchSheet  # class: plugin/calc/sheets.py
_.SymbolicMathTool  # class: plugin/calc/symbolic_math.py
_.TableDelete  # class: plugin/writer/specialized/tables.py
_.TableGetCells  # class: plugin/writer/specialized/tables.py
_.TableInsert  # class: plugin/writer/specialized/tables.py
_.TableList  # class: plugin/writer/specialized/tables.py
_.TableMergeCells  # class: plugin/writer/specialized/tables.py
_.TableSetCell  # class: plugin/writer/specialized/tables.py
_.TableSplitCell  # class: plugin/writer/specialized/tables.py
_.ToolCalcDocumentResearchBase  # class: plugin/calc/base.py
_.ToolCalcImageBase  # class: plugin/calc/base.py
_.ToolCalcWebResearchBase  # class: plugin/calc/base.py
_.ToolDrawDocumentResearchBase  # class: plugin/draw/base.py
_.ToolDrawPythonBase  # class: plugin/draw/base.py
_.ToolDrawWebResearchBase  # class: plugin/draw/base.py
_.ToolWriterDocumentResearchBase  # class: plugin/writer/specialized_base.py
_.ToolWriterPythonBase  # class: plugin/writer/specialized_base.py
_.ToolWriterVisionBase  # class: plugin/writer/specialized_base.py
_.ToolWriterWebResearchBase  # class: plugin/writer/specialized_base.py
_.TrackChangesList  # class: plugin/writer/tracking.py
_.TrackChangesShow  # class: plugin/writer/tracking.py
_.TrackChangesStart  # class: plugin/writer/tracking.py
_.TrackChangesStop  # class: plugin/writer/tracking.py
_.TransformDocumentStructure  # class: plugin/draw/transform.py
_.Undo  # class: plugin/doc/undo.py
_.ValidatePptMasterProject  # class: plugin/ppt_master/tools.py
_.Variables  # attribute: plugin/calc/analysis.py
_.WriteCellRange  # class: plugin/calc/cells.py
_.WriteDocumentSection  # class: plugin/chatbot/writing.py
_.WritingPlanSessionTool  # class: plugin/chatbot/writing.py
_.WritingResearchWeb  # class: plugin/chatbot/writing.py
_.long_running  # variable: plugin/calc/analysis.py

# =============================================================================
# 3. ServiceRegistry and Scripting Domain Registries
#
# Services registered with ServiceRegistry and trusted dispatch functions
# dispatched dynamically by string name across the IPC boundary. Vulture
# cannot trace dynamic string-based dispatch.
# =============================================================================
_.IndexService  # class: plugin/writer/locale/linguistic_index.py
_.ProximityService  # class: plugin/writer/proximity.py
_.dispatch_embedding  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_langdetect  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_languagetool  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_spec_domain  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_sql  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_text  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_vale  # function: plugin/scripting/venv/trusted_dispatch.py
_.dispatch_vision  # function: plugin/scripting/venv/trusted_dispatch.py
_.initialize_all  # method: plugin/framework/service.py

# =============================================================================
# 4. Test-Only Code, Fixtures, Hooks, and Samples
#
# Test hooks, reset helpers, mock injector functions, and runner utilities
# defined in plugin/ that are called exclusively from tests/ (which Vulture
# does not scan by default).
# =============================================================================
_.adopt_chat_sidebar  # function: plugin/chatbot/sidebar_test_hooks.py
_.approval_active  # function: plugin/chatbot/sidebar_test_hooks.py
_.assert_no_empty_graphics  # function: plugin/chatbot/sidebar_test_hooks.py
_.audio_status  # function: plugin/chatbot/sidebar_test_hooks.py
_.clear_fake_stt  # function: plugin/chatbot/sidebar_test_hooks.py
_.clear_fake_tts  # function: plugin/chatbot/sidebar_test_hooks.py
_.clear_research_fluff_words_cache  # function: plugin/chatbot/web_research_cache.py
_.clear_sidebar_chat  # function: plugin/chatbot/sidebar_test_hooks.py
_.close_calc_document  # function: plugin/chatbot/sidebar_test_hooks.py
_.dispatch_undo  # function: plugin/chatbot/sidebar_test_hooks.py
_.ensure_sidebar_chat_mode  # function: plugin/chatbot/sidebar_test_hooks.py
_.flush_sheet_modify_pass_for_tests  # function: plugin/calc/python/sheet_modify.py
_.get_drain_depth  # function: plugin/framework/async_drain_guard.py
_.get_draw_graphics_count  # function: plugin/chatbot/sidebar_test_hooks.py
_.get_suppressed_vcl_pump_count  # function: plugin/framework/async_drain_guard.py
_.get_thread_guard_violations  # function: plugin/chatbot/sidebar_test_hooks.py
_.get_writer_graphics_count  # function: plugin/chatbot/sidebar_test_hooks.py
_.inflate_sidebar_history  # function: plugin/chatbot/sidebar_test_hooks.py
_.inject_wav  # function: plugin/chatbot/sidebar_test_hooks.py
_.insert_user_redline  # function: plugin/chatbot/sidebar_test_hooks.py
_.install_fake_stt  # function: plugin/chatbot/sidebar_test_hooks.py
_.install_fake_tts  # function: plugin/chatbot/sidebar_test_hooks.py
_.list_redlines  # function: plugin/chatbot/sidebar_test_hooks.py
_.native_test  # function: plugin/testing_runner.py
_.next_hello_ok  # function: plugin/chatbot/sidebar_test_hooks.py
_.open_calc_document  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_accept  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_change  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_query_key  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_record  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_reject  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_send_clicked  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_stop  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_stop_mouse  # function: plugin/chatbot/sidebar_test_hooks.py
_.press_stop_rec  # function: plugin/chatbot/sidebar_test_hooks.py
_.current_office  # function: plugin/testing_runner.py
_.reset_config_for_tests  # function: plugin/framework/config.py
_.reset_desktop_create_is_unsafe_for_tests  # function: plugin/framework/uno_context.py
_.reset_extension_update_check_schedule_for_tests  # function: plugin/chatbot/extension_update_check.py
_.reset_frame_sessions  # function: plugin/framework/frame_session.py
_.reset_geometric_runtime_for_tests  # function: plugin/calc/python/geometric_recalc.py
_.reset_history_keepers_for_tests  # function: plugin/chatbot/history_db.py
_.reset_host_pacing_for_tests  # function: plugin/framework/client/request_controls.py
_.reset_i18n  # function: plugin/framework/i18n.py
_.reset_local_unverified_hosts_for_tests  # function: plugin/framework/client/request_controls.py
_.reset_package_extension_id_for_tests  # function: plugin/framework/uno_context.py
_.reset_sentry_state  # function: plugin/framework/async_drain_guard.py
_.reset_suppressed_vcl_pump_count  # function: plugin/framework/async_drain_guard.py
_.set_drain_scheduler_override  # function: plugin/framework/async_stream.py
_.set_fake_vision  # function: plugin/chatbot/sidebar_test_hooks.py
_.set_late_transcript_delay  # function: plugin/chatbot/sidebar_test_hooks.py
_.sidebar_deck_names  # function: plugin/chatbot/sidebar_test_hooks.py
_.slash_popup_state  # function: plugin/chatbot/sidebar_test_hooks.py
_.stop_label  # variable: plugin/chatbot/sidebar_test_hooks.py
_.stub_recorder_child  # function: plugin/chatbot/sidebar_test_hooks.py
_.teardown  # function: plugin/testing_runner.py
_.throwaway_writeragent_json  # function: plugin/testing_runner.py
_.toggle_record_changes  # function: plugin/chatbot/sidebar_test_hooks.py
_.transcript_contains  # function: plugin/chatbot/sidebar_test_hooks.py
_.wait_controls_send_finished  # function: plugin/chatbot/sidebar_test_hooks.py
