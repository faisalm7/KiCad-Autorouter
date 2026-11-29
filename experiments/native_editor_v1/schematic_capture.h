// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <algorithm>
#include <cstdint>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string>
#include <utility>

#include <wx/filename.h>
#include <wx/thread.h>

#include <base_units.h>
#include <lib_symbol.h>
#include <project.h>
#include <richio.h>
#include <sch_draw_panel.h>
#include <sch_edit_frame.h>
#include <sch_field.h>
#include <sch_screen.h>
#include <sch_sheet.h>
#include <sch_symbol.h>
#include <sch_view.h>
#include <schematic.h>
#include <tool/tool_manager.h>
#include <tools/sch_selection_tool.h>

namespace COPPERPATH_NATIVE
{
// The provider must finish the pinned native full-sheet format synchronously and without
// changing the document. Stock FormatSchematicToFormatter takes mutable inputs and writes
// to them. There is intentionally no default provider for that API.
using READ_ONLY_SCHEMATIC_WRITER = bool (*)( OUTPUTFORMATTER&, const SCH_SHEET&, const SCHEMATIC& );

struct SCHEMATIC_FIELD_CAPTURE
{
    wxString document, project, sheetUuid, sheetPath, symbolUuid, reference;
    std::uintptr_t screenIdentity;
    bool fieldSelected;
    VECTOR2I from, to;
    BOX2I fromBounds, toBounds;
    std::string sheetBytes;
};

namespace SCHEMATIC_CAPTURE_DETAIL
{
class SHEET_OUTPUT final : public OUTPUTFORMATTER
{
public:
    std::string bytes;

    std::string Quotes( const std::string& aText ) const override
    {
        if( aText.size() > LIMIT )
            throw std::length_error( "Schematic string exceeds capture limit" );

        return OUTPUTFORMATTER::Quotes( aText );
    }

private:
    static constexpr std::size_t LIMIT = 512 * 1024;

    void write( const char* aData, int aSize ) override
    {
        if( aSize < 0 || static_cast<std::size_t>( aSize ) > LIMIT - bytes.size() )
            throw std::length_error( "Schematic exceeds capture limit" );

        bytes.append( aData, static_cast<std::size_t>( aSize ) );
    }
};

// GetBoundingBox() fills a mutable text cache. The copy retains the real symbol's
// transform and project font metrics. No copy is used to produce schematic bytes.
class REFERENCE_GEOMETRY final : public SCH_FIELD
{
public:
    explicit REFERENCE_GEOMETRY( const SCH_FIELD& aField ) : SCH_FIELD( aField ) { ClearCaches(); }
    ~REFERENCE_GEOMETRY() override { SetParent( nullptr ); }

    // The caller already matched the displayed instance text to this exact literal.
    wxString GetShownText( bool, int ) const override { return GetText(); }
};
}

inline std::optional<SCHEMATIC_FIELD_CAPTURE> CaptureSchematicReferenceMove(
        SCH_EDIT_FRAME& aFrame, const wxString& aExpectedDocument, const VECTOR2I& aFrom,
        const VECTOR2I& aTo, READ_ONLY_SCHEMATIC_WRITER aWriteSheet )
{
    constexpr int limit = schIUScale.mmToIU( 1.0 );
    const std::int64_t dx = static_cast<std::int64_t>( aTo.x ) - aFrom.x;
    const std::int64_t dy = static_cast<std::int64_t>( aTo.y ) - aFrom.y;

    if( !aWriteSheet || !wxIsMainThread() || ( dx == 0 ) == ( dy == 0 )
        || dx < -limit || dx > limit || dy < -limit || dy > limit )
        return std::nullopt;

    const wxFileName document( aExpectedDocument );
    const wxString projectName = wxS( "owned-placement-ordinary" );
    const wxString rootId = wxS( "25adc561-9f83-5f0d-a226-172407434622" );
    const wxString symbolId = wxS( "1b153835-a578-5e27-a2af-f44212b0630c" );
    wxFileName projectFile( document );
    projectFile.SetExt( wxS( "kicad_pro" ) );

    if( aFrame.IsBeingDeleted() || !document.IsAbsolute()
        || document.GetFullName() != projectName + wxS( ".kicad_sch" ) )
        return std::nullopt;

    TOOL_MANAGER* tools = aFrame.GetToolManager();
    auto* tool = tools ? tools->GetTool<SCH_SELECTION_TOOL>() : nullptr;
    if( !tool || ( tools->GetCurrentTool() && tools->GetCurrentTool() != tool ) )
        return std::nullopt;

    const SCH_SELECTION& selection = tool->GetSelection();
    if( selection.Size() != 1 || selection.IsHover() )
        return std::nullopt;

    const SCHEMATIC& schematic = aFrame.Schematic();
    const SCH_SHEET_PATH path = aFrame.GetCurrentSheet(); // Path() caches on this private copy.
    const SCH_SHEET* sheet = path.Last();
    const SCH_SCREEN* screen = path.LastScreen();
    if( !schematic.IsValid() || !schematic.HasHierarchy() || !sheet || !screen
        || sheet != schematic.GetTopLevelSheet( 0 ) || schematic.GetTopLevelSheet( 1 )
        || sheet->GetInstances().size() > 1 || ( !sheet->GetInstances().empty() && !sheet->HasRootInstance() )
        || screen->HasSheets() || screen->GetUuid().AsString() != rootId || sheet->m_Uuid.AsString() != rootId
        || path.Path().AsString() != wxS( "/" ) + rootId || !schematic.GetCurrentVariant().empty()
        || schematic.Project().GetProjectFullName() != projectFile.GetFullPath()
        || schematic.Project().GetProjectName() != projectName
        || schematic.Project().AbsolutePath( screen->GetFileName() ) != aExpectedDocument
        || schematic.GetAreFontsEmbedded() || !schematic.GetEmbeddedFiles()->IsEmpty()
        || screen->Items().size() > 128 || screen->GetLibSymbols().size() > 8 )
        return std::nullopt;

    for( const auto& entry : screen->GetLibSymbols() )
    {
        const LIB_SYMBOL* lib = entry.second;
        if( !lib || lib->GetDrawItems().size() > 64 || lib->GetAreFontsEmbedded() || !lib->EmbeddedFileMap().empty() )
            return std::nullopt;
    }

    const EDA_ITEM* selected = selection.Front();
    const SCH_SYMBOL* target = nullptr;
    const SCH_FIELD* reference = nullptr;
    const KIID_PATH instancePath = path.Path();
    for( const SCH_ITEM* item : screen->Items() )
    {
        if( item->Type() == SCH_GLOBAL_LABEL_T )
            continue;

        const auto* symbol = dynamic_cast<const SCH_SYMBOL*>( item );
        if( !symbol || symbol->GetInstances().size() != 1 || symbol->GetFields().size() > 64 )
            return std::nullopt;

        const auto& instance = symbol->GetInstances().front();
        const SCH_FIELD* field = symbol->GetField( FIELD_T::REFERENCE );
        const LIB_SYMBOL* lib = symbol->GetLibSymbolRef().get();
        if( !lib || lib->GetAreFontsEmbedded() || !lib->EmbeddedFileMap().empty()
            || !field || instance.m_ProjectName != projectName || instance.m_Path != instancePath
            || field->GetText() != instance.m_Reference
            || std::count_if( symbol->GetFields().begin(), symbol->GetFields().end(),
                    []( const SCH_FIELD& f ) { return f.GetId() == FIELD_T::REFERENCE; } ) != 1 )
            return std::nullopt;

        if( instance.m_Reference.CmpNoCase( wxS( "J1" ) ) != 0 && symbol->m_Uuid.AsString() != symbolId )
            continue;

        if( target || instance.m_Reference != wxS( "J1" ) || symbol->m_Uuid.AsString() != symbolId
            || instance.m_Unit != 1 || symbol->GetLibId().Format().wx_str() != wxS( "OwnedPlacement:Dual" )
            || symbol->GetUnitCount() != 1 || symbol->GetTransform() != TRANSFORM()
            || symbol->GetFieldsAutoplaced() != AUTOPLACE_NONE
            || ( selected != symbol && selected != field ) || !selected->IsSelected() || symbol->IsLocked()
            || !field->IsVisible() || field->IsPrivate() || field->IsNameShown()
            || field->GetShownText( &path, true ) != wxS( "J1" )
            || field->GetPosition() != aFrom )
            return std::nullopt;

        target = symbol;
        reference = field;
    }

    auto* canvas = aFrame.GetCanvas();
    if( !target || !canvas || !canvas->GetView() || !canvas->GetView()->IsLayerVisible( reference->GetLayer() ) )
        return std::nullopt;

    try
    {
        SCHEMATIC_CAPTURE_DETAIL::REFERENCE_GEOMETRY geometry( *reference );
        const BOX2I fromBounds = geometry.GetBoundingBox();
        if( fromBounds.GetLeft() + dx < std::numeric_limits<int>::min()
            || fromBounds.GetRight() + dx > std::numeric_limits<int>::max()
            || fromBounds.GetTop() + dy < std::numeric_limits<int>::min()
            || fromBounds.GetBottom() + dy > std::numeric_limits<int>::max() )
            return std::nullopt;

        BOX2I toBounds = fromBounds;
        toBounds.Move( VECTOR2I( static_cast<int>( dx ), static_cast<int>( dy ) ) );

        SCHEMATIC_CAPTURE_DETAIL::SHEET_OUTPUT out;
        if( !aWriteSheet( out, *sheet, schematic ) || out.bytes.empty() )
            return std::nullopt;

        return SCHEMATIC_FIELD_CAPTURE{ aExpectedDocument, projectName, rootId, instancePath.AsString(),
            target->m_Uuid.AsString(), reference->GetText(), reinterpret_cast<std::uintptr_t>( screen ),
            selected == reference, aFrom, aTo, fromBounds, toBounds, std::move( out.bytes ) };
    }
    catch( ... )
    {
        return std::nullopt;
    }
}
}
