// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_schematic_transaction.h"
#include "copperpath_schematic_project_copy.h"
#include <cmath>
#include <sstream>
#include <page_info.h>
#include <geometry/seg.h>
#include <sch_line.h>
#include <sch_label.h>
#include <sch_text.h>
#include <view/view_overlay.h>
#include <gal/painter.h>
#include <gal/graphics_abstraction_layer.h>

namespace COPPERPATH_NATIVE::SCHEMATIC_INDICATOR_DETAIL
{
using SCHEMATIC_TRANSACTION_DETAIL::ROOT;
using SCHEMATIC_TRANSACTION_DETAIL::ReadFile;
using SCHEMATIC_TRANSACTION_DETAIL::SameFile;
using SCHEMATIC_TRANSACTION_DETAIL::SheetBytes;
using json = nlohmann::json;
inline constexpr char BLOCK_SHA[] = "d7293b6b8043686b508d5eb3cfe03bd1b51dd30f0ee3a88491fc57a61f1454f6";
inline constexpr char INSPECT[] = "Inspect indicator context";
inline constexpr char INSPECT_RESISTOR[] = "Inspect selected resistor context";

inline void Require( bool passed, const char* message )
{
    if( !passed )
        throw CAPTURE_REFUSAL( message );
}

inline ROOT Root( SCH_EDIT_FRAME& frame, bool checkDisk = true )
{
    wxString expected, session;
    auto& sch = frame.Schematic();
    Require( wxIsMainThread() && !frame.IsBeingDeleted() && sch.IsValid() && sch.HasHierarchy()
             && wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected )
             && wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session ),
             "Open a saved single-sheet project in the Copperpath schematic editor." );
    const auto path = frame.GetCurrentSheet();
    auto* sheet = path.Last();
    auto* screen = path.LastScreen();
    wxFileName fn( expected );
    const std::filesystem::path file( expected.ToStdString( wxConvUTF8 ) );
    const std::filesystem::path sessionPath( session.ToStdString( wxConvUTF8 ) );
    Require( fn.IsAbsolute() && fn.GetExt() == wxS( "kicad_sch" ) && file.parent_path() == sessionPath / "inspection"
             && ( !checkDisk || std::filesystem::canonical( file ) == file ) && sheet && screen
             && sch.Project().AbsolutePath( screen->GetFileName() ) == expected
             && sheet == sch.GetTopLevelSheet( 0 ) && !sch.GetTopLevelSheet( 1 ) && !screen->HasSheets()
             && sheet->GetScreen() == screen && screen->GetParent() == &sch
             && path.Path().size() == 1 && path.Path().front() == sheet->m_Uuid && sheet->m_Uuid != niluuid
             && screen->GetUuid() == sheet->m_Uuid && sch.GetCurrentVariant().empty(),
             "Indicator insertion supports the active top-level sheet of a protected single-sheet project." );
    fn.SetExt( wxS( "kicad_pro" ) );
    Require( sch.Project().GetProjectFullName() == fn.GetFullPath() && sch.Project().GetProjectName() == fn.GetName(),
             "The open sheet and its saved project do not match. Reopen the intended working copy." );
    return { expected, sheet, screen };
}

inline json Saved( const ROOT& root, SCH_EDIT_FRAME& frame, bool* inspectionOnly = nullptr,
                   bool* electricalCompanion = nullptr, bool changingValue = false, bool tightening = false )
{
    namespace fs = std::filesystem;
    const fs::path file( root.document.ToStdString( wxConvUTF8 ) );
    const fs::path directory = file.parent_path(), session = directory.parent_path();
    std::unique_ptr<DIR, decltype( &closedir )> sd( opendir( session.c_str() ), &closedir );
    std::unique_ptr<DIR, decltype( &closedir )> dd( opendir( directory.c_str() ), &closedir );
    Require( sd && dd, "The protected project folder is unavailable." );
    struct stat original{}, final{}, parent{};
    const int fd = dirfd( dd.get() );
    Require( !fstat( fd, &original ) && !fstat( dirfd( sd.get() ), &parent )
             && original.st_uid == getuid() && parent.st_uid == getuid()
             && !( original.st_mode & 0077 ) && !( parent.st_mode & 0077 ),
             "Reopen the project in its private Copperpath working copy." );
    auto manifest = ReadFile( dirfd( sd.get() ), "session.json" );
    Require( manifest.has_value(), "The saved project identities are unavailable. Reopen the project." );
    const json setup = json::parse( *manifest );
    Require( setup.at( "document" ) == file.string() && setup.at( "editor" ) == "eeschema"
             && setup.at( "session" ) == session.filename().string(),
             "The schematic belongs to a different editor session." );
    const auto& saved = setup.at( "saved_sha256" );
    const std::string stem = file.stem().string();
    const std::set<std::string> allowed{ file.filename().string(), stem+".kicad_pro", stem+".kicad_pcb", stem+".kicad_prl" };
    const bool companion = setup.contains( "sheet_reading_only" );
    if( companion )
    {
        Require( electricalCompanion && inspectionOnly && *inspectionOnly
                 && setup.at( "sheet_reading_only" ) == true && saved.contains( stem + ".kicad_pcb" ),
                 "This larger PCB supports local inspection. Choose Check sheet or ask about a pin." );
        *electricalCompanion = true;
    }
    json observed = json::object(), project;
    while( true )
    {
        errno = 0;
        const dirent* entry = readdir( dd.get() );
        if( !entry )
        {
            Require( !errno, "The working folder changed while checking its files." );
            break;
        }
        const std::string name( entry->d_name );
        if( name == "." || name == ".." )
            continue;
        if( name.starts_with( "~" ) && name.ends_with( ".lck" ) && name.size() > 5
            && allowed.contains( name.substr( 1, name.size()-5 ) ) )
        {
            // Capture again on both sides of the native commit, and at copy time.
            Require( name != "~" + stem + ".kicad_pcb.lck"
                     || ( !changingValue && saved.contains( stem + ".kicad_pcb" ) ),
                     "A board editor lock appeared. Close the board and check the schematic again." );
            struct stat lock{};
            Require( !fstatat( fd, name.c_str(), &lock, AT_SYMLINK_NOFOLLOW ) && S_ISREG( lock.st_mode ),
                     "A project lock does not identify an ordinary file." );
            continue;
        }
        Require( allowed.contains( name ), "This insertion supports stock libraries and a single sheet. The working project has an additional file." );
        if( companion && name == stem + ".kicad_pcb" )
        {
            observed[name] = Sha256Hex( SCHEMATIC_PROJECT_COPY::ReadCompanion( fd, name ), true );
            continue;
        }
        auto bytes = ReadFile( fd, name.c_str() );
        Require( bytes.has_value(), "A saved project file changed or exceeds the supported size." );
        if( name==stem+".kicad_prl" && !saved.contains(name) )
        {
            Require( json::parse(*bytes).is_object(), "The local display-preferences file is unreadable." );
            continue; // A newly generated view-only sidecar has no input design authority.
        }
        observed[name] = Sha256Hex( *bytes );
        if( name == stem+".kicad_pro" )
        {
            if( tightening )
            {
                // A tolerance preview promises a separate project. Check its
                // export policy before starting the worker, then again at save.
                try { project = SCHEMATIC_PROJECT_COPY::CheckedExportSettings( root, file, *bytes ); }
                catch( const std::runtime_error& e ) { throw CAPTURE_REFUSAL( e.what() ); }
            }
            else
                project = json::parse( *bytes );
        }
    }
    Require( !lstat( directory.c_str(), &final ) && SameFile( original, final )
             && saved == observed && observed.contains( file.filename().string() ) && project.is_object(),
             "The saved schematic, project settings or sidecars changed. Reopen the current version." );
    SCHEMATIC_TRANSACTION_DETAIL::CheckRules( frame.Schematic(), project, root.sheet->m_Uuid.AsStdString(), inspectionOnly );
    Require( frame.Schematic().Settings().m_SchDrawingSheetFileName.IsEmpty(),
             "This sheet uses a custom drawing border. Choose a sheet with KiCad’s standard border." );
    return observed;
}

inline std::vector<std::string> Selection( SCH_EDIT_FRAME& frame )
{
    auto* mgr = frame.GetToolManager();
    auto* tool = mgr ? mgr->GetTool<SCH_SELECTION_TOOL>() : nullptr;
    Require( tool && !tool->GetEnteredGroup(), "Leave group editing before proposing an indicator." );
    std::vector<std::string> ids;
    for( EDA_ITEM* item : tool->GetSelection() )
    {
        Require( item && item->m_Uuid != niluuid && ids.size() < 128,
                 "Clear the unsupported selection and inspect this root sheet again." );
        ids.push_back( item->m_Uuid.AsStdString() );
    }
    std::sort( ids.begin(), ids.end() );
    return ids;
}

inline std::array<int,4> Rect( const BOX2I& b )
{
    return { b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom() };
}

inline wxString SelectedPassive( SCH_SELECTION_TOOL& tool, bool capacitor )
{
    const auto& selection = tool.GetSelection();
    if( tool.GetEnteredGroup() || selection.Size() != 1 || selection.IsHover() ) return {};
    const auto* symbol = dynamic_cast<const SCH_SYMBOL*>( selection.Front() );
    if( !symbol || symbol->GetLibId().Format().wx_str() != ( capacitor ? wxS( "Device:C" ) : wxS( "Device:R" ) ) ) return {};
    const auto* field = symbol->GetField( FIELD_T::REFERENCE );
    return field ? field->GetText() : wxString();
}

inline wxString SelectedResistor( SCH_SELECTION_TOOL& tool ) { return SelectedPassive( tool, false ); }

inline BOX2I Usable( const ROOT& root )
{
    const PAGE_INFO& page = root.screen->GetPageSettings();
    Require( page.GetType() == PAGE_SIZE_TYPE::A5 || page.GetType() == PAGE_SIZE_TYPE::A4,
             "Choose an A4 or A5 standard worksheet for this layout check." );
    const int w = KiROUND( page.GetWidthMils()*schIUScale.IU_PER_MILS );
    const int h = KiROUND( page.GetHeightMils()*schIUScale.IU_PER_MILS );
    const int margin = schIUScale.mmToIU( 13 ), bottom = schIUScale.mmToIU( 46 );
    // Stock worksheet title block and its rules occupy the lower right.
    // Reserving the entire bottom band is conservative on both orientations.
    return BOX2I( {margin,margin}, {w-2*margin,h-margin-bottom} );
}

// A percentage can require a longer field even when the resistance stays
// the same. Re-measure on every value capture, including the approval capture.
// The scratch field uses the original symbol transform but has its own cache.
inline void CheckToleranceSpace( const ROOT& root, const SCH_SYMBOL* symbol, const std::string& marking )
{
    const char* problem = "The new tolerance label needs clear space. Move the Value text away from nearby "
                          "symbols or wires in KiCad, then repeat the comparison.";
    const auto* field = symbol ? symbol->GetField( FIELD_T::VALUE ) : nullptr;
    Require( field && field->IsVisible() && !field->IsNameShown() && !field->HasTextVars(), problem );
    SCHEMATIC_CAPTURE_DETAIL::REFERENCE_GEOMETRY sample( *field );
    sample.SetText( wxString::FromUTF8( marking ) );
    Require( sample.GetText().ToStdString( wxConvUTF8 ) == marking, problem );
    BOX2I box = sample.GetBoundingBox();
    Require( box.GetWidth() > 0 && box.GetHeight() > 0, problem );
    box.Inflate( schIUScale.mmToIU( 0.1 ) );
    Require( Usable( root ).Contains( box ) && !box.Intersects( symbol->GetBodyAndPinsBoundingBox() ), problem );
    for( const auto& other : symbol->GetFields() )
        if( &other != field && other.IsVisible() )
            Require( !box.Intersects( other.GetBoundingBox() ), problem );
    for( const auto* item : root.screen->Items() )
        if( item != symbol )
            Require( item && !box.Intersects( item->GetBoundingBox() ), problem );
}

inline std::set<std::string> References( const ROOT& root )
{
    std::set<std::string> refs;
    for( SCH_ITEM* item : root.screen->Items().OfType( SCH_SYMBOL_T ) )
    {
        auto* symbol = static_cast<SCH_SYMBOL*>( item );
        const auto* field = static_cast<const SCH_SYMBOL&>( *symbol ).GetField( FIELD_T::REFERENCE );
        Require( field && refs.insert( field->GetText().ToStdString() ).second,
                 "Annotate the existing symbols with unique references before adding a circuit." );
    }
    return refs;
}

// The exact pinned design block is the only accepted input. Use KiCad's standard
// clipboard loader on its symbols/graphics, never its page, project or embedded settings.
inline std::string BlockItems()
{
    wxString configured;
    Require( wxGetEnv( wxS( "COPPERPATH_NATIVE_INDICATOR_BLOCK" ), &configured ),
             "The reviewed indicator block is missing from this installation." );
    const std::filesystem::path path( configured.ToStdString( wxConvUTF8 ) );
    Require( path.is_absolute() && std::filesystem::canonical( path ) == path,
             "The installed indicator block has an unexpected location." );
    std::unique_ptr<DIR, decltype( &closedir )> dir( opendir( path.parent_path().c_str() ), &closedir );
    const auto source = dir ? ReadFile( dirfd( dir.get() ), path.filename().c_str() ) : std::nullopt;
    Require( source && Sha256Hex( *source ) == BLOCK_SHA, "Repair the installation to restore the reviewed indicator block." );
    std::string result;
    int depth = 0, count = 0;
    std::size_t start = 0;
    bool quote = false, escape = false;
    for( std::size_t i = 0; i < source->size(); ++i )
    {
        const char c = ( *source )[i];
        if( quote )
        {
            if( escape ) escape = false;
            else if( c == '\\' ) escape = true;
            else if( c == '"' ) quote = false;
        }
        else if( c == '"' ) quote = true;
        else if( c == '(' )
        {
            if( ++depth == 2 ) start = i;
        }
        else if( c == ')' && --depth == 1 )
        {
            const std::size_t end = source->find_first_of( " \r\n\t)", start+1 );
            const auto key = source->substr( start+1, end-start-1 );
            if( key == "lib_symbols" || key == "symbol" || key == "wire" || key == "label" || key == "text" )
            {
                result += source->substr( start, i-start+1 ) + "\n";
                ++count;
            }
        }
    }
    Require( !quote && !depth && count == 20, "The reviewed block content could not be identified." );
    return result;
}

struct ADDITIONS
{
    INDICATOR plan{};
    VECTOR2I offset;
    std::vector<std::unique_ptr<SCH_ITEM>> items;
    std::vector<SCH_ITEM*> Pointers() const
    {
        std::vector<SCH_ITEM*> result;
        for( const auto& item : items )
            result.push_back( item.get() );
        return result;
    }
};

inline KIID NewId( const std::string& seed, const KIID& old )
{
    std::string h = Sha256Hex( seed + ":" + old.AsStdString() );
    Require( h.size() == 64, "An item identity could not be created." );
    // RFC 9562 version 8, tagged deterministic SHA-256 construction.
    h[12] = '8';
    const int nibble = h[16] <= '9' ? h[16]-'0' : h[16]-'a'+10;
    h[16] = "89ab"[nibble & 3];
    return KIID( h.substr(0,8)+"-"+h.substr(8,4)+"-"+h.substr(12,4)+"-"+h.substr(16,4)+"-"+h.substr(20,12) );
}

struct BRIEF
{
    int minimum, maximum, current, ohms;
};

inline BRIEF Brief( const std::string& request )
{
    std::istringstream values( request );
    std::string name;
    int low=0, high=0, current=0;
    values >> name >> low >> high >> current;
    Require( values && name=="Indicator" && low>=4750 && low<=high && high<=5250
             && current>0 && current<=100000
             && request=="Indicator "+std::to_string(low)+" "+std::to_string(high)+" "+std::to_string(current),
             "Give a positive DC range within 4.75–5.25 V and a positive current ceiling for this indicator." );
    for( int ohms : {2700,3300} )
        if( std::int64_t(high)*100000 <= std::int64_t(current)*ohms*99
            && std::int64_t(high)*high*100 <= std::int64_t(100000)*ohms*99 )
            return {low,high,current,ohms};
    throw CAPTURE_REFUSAL( "Neither reviewed resistor can meet this current ceiling. Revise the limit or choose a different design." );
}

inline std::string VoltageText( int mv )
{
    const auto tail=std::to_string(1000+mv%1000).substr(1);
    std::string volts=std::to_string(mv/1000)+"."+tail;
    while( volts.back()=='0' ) volts.pop_back();
    if( volts.back()=='.' ) volts.pop_back();
    return volts;
}

// KiCad 10.0.8 runs CleanUp over the whole current screen after recording
// the undo list, and again during Undo/Redo. Only a screen with no possible
// topology cleanup is safe for the add-only history record.
inline void RequireStableWires( SCH_SCREEN& screen )
{
    std::vector<SCH_LINE*> wires;
    for( SCH_ITEM* item : screen.Items() )
    {
        Require( item->Type()!=SCH_JUNCTION_T && item->Type()!=SCH_NO_CONNECT_T,
                 "Junction and no-connect cleanup cannot yet be preserved through this indicator's Undo." );
        if( item->Type()!=SCH_LINE_T )
            continue;
        auto* wire=static_cast<SCH_LINE*>(item);
        Require( wire->GetLayer()==LAYER_WIRE && !wire->IsNull(),
                 "This operation cannot preserve a bus or zero-length wire through native Undo." );
        for( SCH_LINE* old : wires )
        {
            if( !old->IsParallel(wire) || !old->IsStrokeEquivalent(wire) )
                continue;
            // Ignore possible junction exemptions deliberately. A saved wire
            // boundary remains protected even if a future cleanup might keep it.
            std::unique_ptr<SCH_LINE> merged(wire->MergeOverlap(&screen,old,false));
            Require( !merged, "This sheet contains touching or overlapping collinear wires. Their existing identities cannot be guaranteed through native Undo." );
        }
        wires.push_back(wire);
    }
}

// Work only on the independently SHA-pinned library block, on its private
// screen, before assigning proposal identities, capturing the candidate or
// showing it. Keep labels stationary on the new continuous conductive spans.
inline void PrepareWireSpans( SCH_SCREEN& screen )
{
    unsigned joined=0;
    while( true )
    {
        std::vector<SCH_LINE*> wires;
        for( SCH_ITEM* item : screen.Items().OfType(SCH_LINE_T) )
            wires.push_back(static_cast<SCH_LINE*>(item));
        std::sort(wires.begin(),wires.end(),[](const auto* a,const auto* b){return a->m_Uuid<b->m_Uuid;});
        bool changed=false;
        for( std::size_t i=0; i<wires.size() && !changed; ++i )
        {
            for( std::size_t j=i+1; j<wires.size() && !changed; ++j )
            {
                auto* a=wires[i];
                auto* b=wires[j];
                if( !a->IsParallel(b) || !a->IsStrokeEquivalent(b) )
                    continue;
                std::unique_ptr<SCH_LINE> span(b->MergeOverlap(&screen,a,true));
                if( !span )
                    continue;
                const auto endpoints=a->GetConnectionPoints();
                std::vector<VECTOR2I> shared;
                for( const auto& end : endpoints )
                    if( b->IsEndPoint(end) ) shared.push_back(end);
                Require( shared.size()==1 && !screen.IsJunction(shared.front()),
                         "The reviewed circuit has an overlapping wire or an electrical branch at a proposed join." );
                const VECTOR2I joint=shared.front();
                unsigned localLabels=0;
                for( SCH_ITEM* other : screen.Items() )
                {
                    if( other==a || other==b ) continue;
                    if( other->Type()==SCH_LABEL_T && other->GetPosition()==joint ){ ++localLabels; continue; }
                    if( other->Type()==SCH_LINE_T )
                    {
                        auto* line=static_cast<SCH_LINE*>(other);
                        Require( !SEG(line->GetStartPoint(),line->GetEndPoint()).Contains(joint),
                                 "A third wire touches the indicator join. A branched connection needs separate review." );
                    }
                    const auto pins=other->GetConnectionPoints();
                    Require( std::find(pins.begin(),pins.end(),joint)==pins.end(),
                             "A component pin or another electrical endpoint would lose a protected wire boundary." );
                }
                Require( localLabels==1, "A reviewed wire join must carry exactly one local net label." );
                Require( screen.Remove(a,false), "Cannot remove a wire from the detached block." );
                std::unique_ptr<SCH_LINE> first(a);
                Require( screen.Remove(b,false), "Cannot remove the second wire from the detached block." );
                std::unique_ptr<SCH_LINE> second(b);
                // MergeOverlap kept the first input's UUID, the smaller library
                // UUID. It receives a new per-revision UUID below like every item.
                Require( span->m_Uuid==a->m_Uuid, "KiCad did not preserve the reviewed wire-span identity." );
                screen.Append(span.get(),false);
                span.release();
                ++joined;
                changed=true;
            }
        }
        if( !changed ) break;
    }
    Require( joined==3 && screen.Items().size()==16,
             "The reviewed indicator did not produce the expected seven straight wire spans." );
    RequireStableWires(screen);
}

inline ADDITIONS Prepare( SCH_EDIT_FRAME& frame, const ROOT& root, const std::string& selection,
                          const std::string& live, const std::string& request )
{
    const BRIEF brief = Brief( request );
    RequireStableWires(*root.screen);
    const auto refs = References( root );
    std::set<std::string> labels, ids;
    std::set<wxString> usedLibraries;
    std::vector<BOX2I> occupied;
    for( SCH_ITEM* item : root.screen->Items() )
    {
        ids.insert( item->m_Uuid.AsStdString() );
        if( auto* sym = dynamic_cast<SCH_SYMBOL*>( item ) )
        {
            usedLibraries.insert(sym->GetSchSymbolLibraryName());
            for( const auto& pin : sym->GetRawPins() ) ids.insert( pin->m_Uuid.AsStdString() );
        }
        if( const auto* label = dynamic_cast<const SCH_LABEL_BASE*>( item ) )
            labels.insert( label->GetText().ToStdString( wxConvUTF8 ) );
        // Actual KiCad bounds include visible text fields and pin bodies.
        BOX2I box = item->GetBoundingBox();
        box.Inflate( schIUScale.mmToIU( 2.54 ) );
        occupied.push_back( box );
    }
    // SCH_SCREEN::Remove retires a cached library definition when removing
    // its last symbol. Otherwise Undo could erase an originally unused definition.
    for( const auto& [name, lib] : root.screen->GetLibSymbols() )
        Require( usedLibraries.contains(name), "This sheet has an unused cached symbol. Its exact recovery after Undo is unqualified." );
    ADDITIONS result;
    result.plan.selection = selection;
    result.plan.minMv=brief.minimum; result.plan.maxMv=brief.maximum; result.plan.maxUa=brief.current;
    result.plan.resistanceOhm = brief.ohms;
    for( std::string prefix : { "J", "R", "D" } )
    {
        int n=1;
        while( refs.contains( prefix+std::to_string(n) ) ) ++n;
        result.plan.refs.push_back( prefix+std::to_string(n) );
    }
    for( std::string base : { "VIN+", "LED_A", "RETURN" } )
    {
        std::string name=base;
        int n=1;
        while( labels.contains(name) ) name=base+"_"+std::to_string(++n);
        result.plan.nets.push_back( name );
    }
    const std::string raw = BlockItems();
    STRING_LINE_READER reader( raw, wxS( "Copperpath reviewed indicator" ) );
    SCH_SHEET detached;
    auto* temporary = new SCH_SCREEN( &frame.Schematic() );
    detached.SetScreen( temporary );
    SCH_IO_KICAD_SEXPR io;
    io.LoadContent( reader, &detached );
    Require( temporary->Items().size()==19 && temporary->GetLibSymbols().size()==3,
             "KiCad could not load all reviewed indicator parts and wires." );
    PrepareWireSpans(*temporary);
    std::vector<SCH_ITEM*> items;
    for( SCH_ITEM* item : temporary->Items() ) items.push_back( item );
    const std::string seed = "Copperpath schematic.indicator.insert/1:"+Sha256Hex(live)+":"+request;
    auto renew = [&]( EDA_ITEM& item ){
        const KIID id = NewId( seed, item.m_Uuid );
        Require( ids.insert( id.AsStdString() ).second, "An item identity already exists. Inspect the unchanged sheet." );
        const_cast<KIID&>( item.m_Uuid ) = id;
    };
    const auto& path = frame.GetCurrentSheet();
    for( SCH_ITEM* item : items )
    {
        Require( temporary->Remove( item, false ), "The detached block could not be transferred to its private proposal." );
        result.items.emplace_back( item );
        item->SetParent( root.screen );
        renew( *item );
        result.plan.itemIds.push_back( item->m_Uuid.AsStdString() );
        if( auto* sym = dynamic_cast<SCH_SYMBOL*>( item ) )
        {
            const std::string ref = sym->GetField(FIELD_T::REFERENCE)->GetText().ToStdString();
            const auto idx = ref=="J1" ? 0U : ref=="R1" ? 1U : 2U;
            Require( (idx!=2 || ref=="D1") && sym->GetInstances().size()==1 && sym->GetRawPins().size()==2,
                     "The reviewed symbol or its pins could not be resolved." );
            auto instance = sym->GetInstances().front();
            sym->RemoveInstance( instance.m_Path );
            instance.m_Path = path.Path();
            instance.m_ProjectName = frame.Schematic().Project().GetProjectName();
            instance.m_Reference = wxString::FromUTF8(result.plan.refs[idx]);
            sym->AddHierarchicalReference( instance );
            sym->SetRef( &path, instance.m_Reference );
            for( const auto& pin : sym->GetRawPins() ) renew(*pin);
            if( idx==1 && brief.ohms==3300 )
            {
                sym->GetField(FIELD_T::VALUE)->SetText( wxS("3.3k") );
                sym->SetFieldText( wxS("Manufacturer Part Number"), wxS("CRCW06033K30FKEA") );
            }
        }
        else if( item->Type()==SCH_TEXT_T )
        {
            auto* note=static_cast<SCH_TEXT*>(item);
            if( note->GetText()==wxS("4.75–5.25 V DC") )
            {
                std::string voltage=VoltageText(brief.minimum);
                if( brief.maximum!=brief.minimum ) voltage+="–"+VoltageText(brief.maximum);
                note->SetText(wxString::FromUTF8(voltage+" V DC"));
            }
        }
        else if( item->Type()==SCH_LABEL_T )
        {
            auto* label=static_cast<SCH_LABEL*>(item);
            const wxString text=label->GetText();
            const auto idx = text==wxS("VIN+") ? 0U : text==wxS("LED_A") ? 1U : 2U;
            Require( idx!=2 || text==wxS("RETURN"), "An indicator terminal label was not recognized." );
            label->SetText( wxString::FromUTF8(result.plan.nets[idx]) );
        }
    }
    std::sort( result.plan.itemIds.begin(),result.plan.itemIds.end() );
    BOX2I ink = result.items.front()->GetBoundingBox();
    for( const auto& item : result.items ) ink.Merge( item->GetBoundingBox() );
    const auto page = Usable(root);
    const int grid = schIUScale.MilsToIU(50), step=4*grid;
    const auto ceilGrid = [grid](int v){ return static_cast<int>(std::ceil(double(v)/grid))*grid; };
    const int x0=ceilGrid(page.GetLeft()-ink.GetLeft()), y0=ceilGrid(page.GetTop()-ink.GetTop());
    for( int dy=y0; ink.GetBottom()+dy<=page.GetBottom(); dy+=step )
        for( int dx=x0; ink.GetRight()+dx<=page.GetRight(); dx+=step )
        {
            BOX2I candidate=ink;
            candidate.Move({dx,dy});
            if( !page.Contains(candidate) || std::any_of(occupied.begin(),occupied.end(),
                    [&](const auto& box){return box.Intersects(candidate);}) )
                continue;
            result.offset={dx,dy};
            for( const auto& item : result.items ) item->Move(result.offset);
            BOX2I actual=result.items.front()->GetBoundingBox();
            for( const auto& item : result.items ) actual.Merge(item->GetBoundingBox());
            Require( actual==candidate, "KiCad reported inconsistent drawn bounds. No circuit was inserted." );
            result.plan.inkBounds=Rect(actual);
            return result;
        }
    throw CAPTURE_REFUSAL( "This sheet has no clear area large enough for the complete indicator. Make room or use a blank sheet." );
}
} // namespace COPPERPATH_NATIVE::SCHEMATIC_INDICATOR_DETAIL

namespace COPPERPATH_NATIVE::SCHEMATIC_INDICATOR_DETAIL
{
inline json Action( const INDICATOR& plan )
{
    return { {"schema","copperpath.editor-indicator/1"}, {"operation","schematic.indicator.insert"},
             {"state","proposed"}, {"status","proposed"}, {"requires_editor_approval",true}, {"selection",plan.selection},
             {"min_mv",plan.minMv}, {"max_mv",plan.maxMv}, {"max_ua",plan.maxUa}, {"resistance_ohm",plan.resistanceOhm},
             {"refs",plan.refs}, {"nets",plan.nets}, {"item_ids",plan.itemIds}, {"ink_bounds",plan.inkBounds} };
}

inline std::string Prospective( SCH_EDIT_FRAME& frame, const ROOT& root, const ADDITIONS& additions )
{
    SCHEMATIC_CAPTURE_DETAIL::SHEET_OUTPUT output;
    Require( SCH_IO_KICAD_SEXPR::WriteSheetWithAdditions( output, *root.sheet, frame.Schematic(),
                                                         additions.Pointers() ) && !output.bytes.empty(),
             "KiCad could not reproduce the complete sheet with these additions. No change was made." );
    return std::move( output.bytes );
}

// This overlay owns all its detached SCH_ITEMs. The normal KiCad schematic
// painter draws their real symbols, fields, labels and wires. No ghost enters
// the real screen, selection, connectivity graph or native history.
class PREVIEW final : public KIGFX::VIEW_OVERLAY
{
public:
    explicit PREVIEW( ADDITIONS&& added ) : m_items( std::move( added.items ) )
    {
        const auto& b = added.plan.inkBounds;
        const int pad = schIUScale.mmToIU( 0.8 );
        SetIsFill( false );
        SetIsStroke( true );
        SetStrokeColor( KIGFX::COLOR4D( 0.14, 0.72, 0.80, 1.0 ) );
        SetLineWidth( schIUScale.mmToIU( 0.15 ) );
        Rectangle( VECTOR2D(b[0]-pad,b[1]-pad), VECTOR2D(b[2]+pad,b[3]+pad) );
    }

    void ViewDraw( int layer, KIGFX::VIEW* view ) const override
    {
        KIGFX::VIEW_OVERLAY::ViewDraw( layer, view );
        auto* painter=view->GetPainter();
        if( !painter ) return;
        auto& gal=*view->GetGAL();
        KIGFX::GAL_SCOPED_ATTRS attributes( gal,KIGFX::GAL_SCOPED_ATTRS::LAYER_DEPTH );
        gal.SetLayerDepth( gal.GetMinDepth() );
        for( const auto& item : m_items )
        {
            for( int nativeLayer : item->ViewGetLayers() )
                if( nativeLayer != LAYER_SELECTION_SHADOWS && nativeLayer != LAYER_DANGLING
                    && nativeLayer != LAYER_NET_COLOR_HIGHLIGHT && nativeLayer != LAYER_OP_VOLTAGES
                    && view->IsLayerVisible( nativeLayer ) )
                    painter->Draw( item.get(), nativeLayer );
            if( const auto* sym = dynamic_cast<const SCH_SYMBOL*>(item.get()) )
                for( const auto& field : sym->GetFields() )
                    if( field.IsVisible() && view->IsLayerVisible(field.GetDefaultLayer()) )
                        painter->Draw( &field,field.GetDefaultLayer() );
        }
    }
private:
    std::vector<std::unique_ptr<SCH_ITEM>> m_items;
};
}

namespace COPPERPATH_NATIVE
{
inline std::optional<SELECTION_FACTS> ReadIndicatorSelection( SCH_EDIT_FRAME& frame, wxString& document )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    try
    {
        const auto root=Root(frame,false);
        document=root.document;
        auto* tool=frame.GetToolManager()->GetTool<SCH_SELECTION_TOOL>();
        if( !tool || tool->GetSelection().Empty() || tool->GetSelection().IsHover() ) return std::nullopt;
        const auto ids=Selection(frame);
        const auto sheet=root.sheet->m_Uuid.AsString();
        const auto fingerprint=ids.size()==1 ? wxString::FromUTF8(ids.front())
                                              : sheet+wxS("@")+wxString::FromUTF8(Sha256Hex(json(ids).dump()));
        const auto* first=dynamic_cast<const SCH_ITEM*>(tool->GetSelection().Front());
        if( !first ) return std::nullopt;
        wxString label=first->GetFriendlyName();
        if( const auto* sym=dynamic_cast<const SCH_SYMBOL*>(first) )
        {
            if( const auto* field=sym->GetField(FIELD_T::REFERENCE) ) label=field->GetText();
        }
        if( ids.size()>1 ) label=wxString::Format(wxS("%zu selected items"),ids.size());
        return SELECTION_FACTS{document,fingerprint,label,wxS("/")+sheet,first->GetPosition(),
                               first->GetBoundingBox(),schIUScale.IU_PER_MM,{}, {}, !SelectedResistor(*tool).empty()};
    }
    catch( ... ) { return std::nullopt; }
}

inline std::optional<PCB_CAPTURE> CaptureSchematicIndicator( SCH_EDIT_FRAME& frame, const std::string& request )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    try
    {
        auto root=Root(frame);
        const bool nominal = IsPassiveChange( request );
        const bool capacitorRead = request == INSPECT_CAPACITOR;
        const bool capacitor = capacitorRead || IsCapacitorChange( request );
        const bool passiveRead = capacitorRead || request == INSPECT_RESISTOR;
        const bool electrical = request == SHEET_CHECK;
        const bool inspecting = nominal || passiveRead || electrical || request == INSPECT;
        auto* tool = frame.GetToolManager()->GetTool<SCH_SELECTION_TOOL>();
        const auto resistor = inspecting && !electrical && tool ? SelectedPassive( *tool, capacitor ) : wxString();
        Require( !( nominal || passiveRead ) || !resistor.empty(), capacitor ? "Select one Device:C capacitor body on the current sheet." : "Select one resistor body on the current sheet." );
        bool tightening = false;
        if( nominal && !capacitor && request.ends_with( '%' ) )
        {
            const auto from = request.find( " from " ), to = request.find( " to " );
            if( from != request.npos && to != request.npos && to > from+6 )
            {
                const auto old = request.substr( from+6, to-from-6 ), next = request.substr( to+4 );
                const auto split = next.find( ' ' );
                if( split != next.npos && TightenedMarking( old, next.substr( split+1 ) ) == next )
                {
                    tightening = true;
                    CheckToleranceSpace( root, dynamic_cast<const SCH_SYMBOL*>( tool->GetSelection().Front() ), next );
                }
            }
        }
        if( ( nominal || passiveRead ) && wxGetEnv( wxS( "COPPERPATH_NATIVE_PAD_PARENT" ), nullptr ) )
            throw CAPTURE_REFUSAL( "This linked sheet is for inspection. Use Check sheet for pin details. "
                                   "To change a value, save any work separately, close the linked editors "
                                   "and open the saved schematic directly in Copperpath." );
        bool inspectionOnly = electrical;
        bool largeCompanion = false;
        auto saved = Saved( root, frame, passiveRead || electrical ? &inspectionOnly : nullptr,
                            electrical ? &largeCompanion : nullptr, nominal, tightening );
        std::optional<std::string> live;
        if( !inspectionOnly )
        {
            // A PCB changes the required terminal checks, not the representation of
            // an ordinary junction. Use the same bounded value writer for the draft,
            // preview, transaction and Undo readback. Never edit an inspection snapshot.
            if( nominal || passiveRead )
            {
                SCHEMATIC_CAPTURE_DETAIL::SHEET_OUTPUT output;
                const bool supply = request == INSPECT_RESISTOR
                                    || ( nominal && !capacitor && request.ends_with( " 1%" ) );
                if( SCH_IO_KICAD_SEXPR::WriteValueSnapshot( output, *root.sheet, frame.Schematic(), supply )
                    && !output.bytes.empty() )
                    live = std::move( output.bytes );
            }
            else
                live = SheetBytes( frame.Schematic(), root );
        }
        if( ( passiveRead || electrical ) && !live )
        {
            SCHEMATIC_CAPTURE_DETAIL::SHEET_OUTPUT output;
            Require( SCH_IO_KICAD_SEXPR::WriteInspectionSheetSnapshot( output, *root.sheet, frame.Schematic() )
                     && !output.bytes.empty(), "Copperpath cannot capture every object on this sheet. Use KiCad’s Electrical Rules Checker for the full design." );
            live = std::move( output.bytes );
            inspectionOnly = true;
        }
        Require( live.has_value(), "This operation supports a small flat sheet with ordinary single-unit symbols, labels, text and straight wires. The existing sheet will stay intact." );
        const auto ids=Selection(frame);
        const auto page = electrical || nominal ? BOX2I() : Usable( root );
        const auto refs = electrical ? std::set<std::string>{} : References( root );
        const std::string sheet=root.sheet->m_Uuid.AsStdString();
        const std::string selection=ids.empty() ? sheet : sheet+"@"+Sha256Hex(json(ids).dump());
        PCB_CAPTURE captured{ {root.Identity(),selection,std::move(*live),saved.dump(),request},
                              "Schematic sheet", {0,0} };
        captured.selectedResistor = resistor.ToStdString( wxConvUTF8 );
        if( passiveRead && !resistor.empty() )
        {
            auto* symbol = dynamic_cast<const SCH_SYMBOL*>( tool->GetSelection().Front() );
            const auto* value = symbol ? symbol->GetField( FIELD_T::VALUE ) : nullptr;
            if( value ) captured.resistorMarking = value->GetText().ToStdString( wxConvUTF8 );
        }
        captured.selectedSheetSymbol = electrical && ids.size() == 1 && tool && !tool->GetSelection().IsHover()
                && dynamic_cast<const SCH_SYMBOL*>( tool->GetSelection().Front() );
        const std::filesystem::path working( root.document.ToStdString( wxConvUTF8 ) );
        try
        {
            const auto original = SCHEMATIC_PROJECT_COPY::ExternalSheet( working );
            wxString parent;
            json locks = nullptr;
            if( electrical && wxGetEnv( wxS( "COPPERPATH_NATIVE_PAD_PARENT" ), &parent ) )
            {
                Require( !original.empty() && wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), nullptr ),
                         "Reopen this pin from the checked PCB." );
                locks = json::parse( parent.ToStdString( wxConvUTF8 ) ).at( "locks" );
            }
            captured.sourceNotices = SCHEMATIC_PROJECT_COPY::NoticeIdentity(
                    SCHEMATIC_PROJECT_COPY::OriginalNotices( original, saved,
                            passiveRead || electrical ? &inspectionOnly : nullptr, largeCompanion, locks ) );
            if( !inspecting )
            {
                SCHEMATIC_PROJECT_COPY::FD files( open( working.parent_path().c_str(),
                                                        O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
                SCHEMATIC_PROJECT_COPY::CheckDependencies( root, working,
                        SCHEMATIC_PROJECT_COPY::PinnedFiles( files.fd, saved ) );
            }
        }
        catch( const std::exception& error )
        {
            throw CAPTURE_REFUSAL( error.what() );
        }
        captured.schematicInspectionOnly = inspectionOnly;
        // Internal binding only. Never construct a worker command, proposal
        // or apply token until Begin recaptures the complete explicit change.
        if( capacitorRead ) return captured;
        json context{
            {"operation",capacitor ? "schematic.capacitor.value" : nominal ? "schematic.resistor.value" : electrical ? "schematic.electrical.inspect" : inspectionOnly ? "schematic.resistor.inspect" : "schematic.indicator.insert"},{"document",root.document.ToStdString(wxConvUTF8)},
            {"instance",root.Identity()},{"sheet_uuid",sheet},{"project",frame.Schematic().Project().GetProjectName().ToStdString(wxConvUTF8)},
            {"selection",selection},{"selected_ids",ids},{"saved_sha256",saved},{"revision_sha256",Sha256Hex(captured.revision.live)},
            {"source_item_count",root.screen->Items().size()},{"source_refs",refs},{"usable_bounds",Rect(page)}
        };
        if( !inspecting )
        {
            auto occupied=json::object();
            for( SCH_ITEM* item : root.screen->Items() )
                occupied[item->m_Uuid.AsStdString()]=Rect(item->GetBoundingBox());
            context["occupied_bounds"]=std::move(occupied);
            auto added=Prepare(frame,root,selection,captured.revision.live,request);
            captured.proposedSheet=Prospective(frame,root,added);
            context["approved"]=Action(added.plan);
            context["translation_iu"]={added.offset.x,added.offset.y};
            context["candidate_sha256"]=Sha256Hex(captured.proposedSheet);
        }
        captured.structuredRequest=json({{"schema","copperpath.editor-request/1"},{"request",request},{"context",context}}).dump();
        return captured;
    }
    catch( const CAPTURE_REFUSAL& ) { throw; }
    catch( ... ) { throw CAPTURE_REFUSAL( "KiCad could not verify the schematic, its working folder and the saved rules. Reopen the project before continuing." ); }
}

inline bool FocusSchematicPeerPin( SCH_EDIT_FRAME& frame, const SCHEMATIC_PEER_PIN& peer )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    const auto root = Root( frame, false );
    const auto& path = frame.GetCurrentSheet();
    auto* tool = frame.GetToolManager()->GetTool<SCH_SELECTION_TOOL>();
    if( !tool || !frame.GetCanvas() ) return false;
    const auto selection = Selection( frame );
    SCH_SYMBOL* source = nullptr;
    if( peer.sheetReading )
    {
        if( !peer.sourceReference.empty() || !peer.sourcePin.empty() ) return false;
    }
    else
    {
        if( SelectedResistor( *tool ).ToStdString( wxConvUTF8 ) != peer.sourceReference ) return false;
        source = dynamic_cast<SCH_SYMBOL*>( tool->GetSelection().Front() );
        if( !source || source->GetRef( &path, false ).ToStdString( wxConvUTF8 ) != peer.sourceReference )
            return false;
        const auto sourcePins = source->GetPins( &path );
        if( std::count_if( sourcePins.begin(), sourcePins.end(), [&]( const SCH_PIN* pin ){
                    return pin && pin->GetNumber().ToStdString( wxConvUTF8 ) == peer.sourcePin;
                } ) != 1 ) return false;
    }

    SCH_SYMBOL* symbol = nullptr;
    for( SCH_ITEM* item : root.screen->Items().OfType( SCH_SYMBOL_T ) )
    {
        auto* candidate = static_cast<SCH_SYMBOL*>( item );
        if( candidate->GetRef( &path, false ).ToStdString( wxConvUTF8 ) != peer.reference ) continue;
        if( symbol || candidate == source || candidate->m_Uuid == niluuid
            || candidate->m_Uuid.AsStdString() != peer.symbolUuid ) return false;
        symbol = candidate;
    }
    if( !symbol ) return false;

    SCH_PIN* pin = nullptr;
    for( auto* candidate : symbol->GetPins( &path ) )
    {
        if( !candidate || candidate->GetNumber().ToStdString( wxConvUTF8 ) != peer.number ) continue;
        if( pin || candidate->GetParentSymbol() != symbol || candidate->m_Uuid == niluuid
            || candidate->m_Uuid.AsStdString() != peer.pinUuid || !candidate->IsVisible() ) return false;
        pin = candidate;
    }
    if( !pin ) return false;

    // At whole-sheet scale, moving the crosshair alone leaves pin labels
    // unreadable. Frame the verified contact once, on explicit navigation.
    // Keep any closer zoom and leave further pan and zoom to the operator.
    auto* view = frame.GetCanvas()->GetView();
    if( !view ) return false;
    const BOX2D visible = view->GetViewport();
    if( visible.GetWidth() <= 0 || visible.GetHeight() <= 0 ) return false;
    const VECTOR2D point( pin->GetFocusPosition() );
    const VECTOR2D size( schIUScale.mmToIU( 60 ), schIUScale.mmToIU( 42 ) );
    const bool modified = frame.IsContentModified();
    if( visible.GetWidth() > size.x && visible.GetHeight() > size.y )
        view->SetViewport( BOX2D( point - size * 0.5, size ) );
    else
        view->SetCenter( point );

    // FocusOnItem refreshes the view and can update the screen's spatial index.
    // Keep it outside the item traversal and leave the actual editor selection intact.
    frame.FocusOnItem( pin, true );
    frame.GetCanvas()->Refresh();
    return view->GetViewport().Contains( point ) && pin->IsBrightened()
           && frame.GetCurrentSheet().LastScreen() == root.screen
           && frame.IsContentModified() == modified && Selection( frame ) == selection;
}

// Only a fresh working copy opened from a checked PCB reading receives this dossier.
inline wxString FocusSavedSchematicSymbol( SCH_EDIT_FRAME& frame )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    namespace fs = std::filesystem;
    const auto root = Root( frame );
    wxString session, expected;
    const bool project = ProjectGateSourceView();
    if( !frame.GetCanvas() || frame.IsContentModified() || !Selection( frame ).empty()
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session )
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SAVED_SYMBOL_FOCUS_SHA256" ), &expected )
        || !( project ? ProjectSourceViewStillMatches( session, root.document )
                      : SavedProjectStillMatches( session, root.document ) ) ) return {};
    const auto dossier = fs::path( session.ToStdString( wxConvUTF8 ) ) / "saved-symbol-focus.json";
    if( fs::canonical( dossier ) != dossier || !fs::is_regular_file( fs::symlink_status( dossier ) ) ) return {};
    const auto bytes = ReadResult( wxString::FromUTF8( dossier.string() ), 2048 );
    if( !DigestMatches( bytes, expected.ToStdString() ) ) return {};
    const auto target = json::parse( bytes );
    const fs::path sheet( root.document.ToStdString( wxConvUTF8 ) );
    const bool split = !project && target.contains( "section" );
    const bool pad = !project && target.contains( "pin" );
    if( !target.is_object() || target.size() != ( project ? 8u : split ? 11u : pad ? 8u : 7u )
        || target.at( "sheet" ) != sheet.filename().string()
        || target.at( "root_uuid" ) != root.sheet->m_Uuid.AsStdString()
        || !CanonicalPcbId( target.at( "symbol_uuid" ).get<std::string>() )
        || !DigestMatches( ReadResult( root.document, 512 * 1024 ), target.at( "sheet_sha256" ).get<std::string>() ) )
        return {};
    if( project && ( !target.at( "unit" ).is_number_integer() || target.at( "unit" ) < 1 || target.at( "unit" ) > 26 ) )
        return {};
    if( split && ( !pad || !target.at( "pin" ).is_string() || target.at( "pin" ).get_ref<const std::string&>().empty()
                   || !target.at( "sections" ).is_number_integer() || target.at( "sections" ) < 2
                   || target.at( "sections" ) > 3 || !target.at( "section" ).is_number_integer()
                   || target.at( "section" ) < 1 || target.at( "section" ) > target.at( "sections" )
                   || !CanonicalPcbId( target.at( "pin_uuid" ).get<std::string>() ) ) ) return {};
    const int unit = project ? target.at( "unit" ).get<int>() : split ? target.at( "section" ).get<int>() : 0;
    std::set<int> sections;
    const auto& path = frame.GetCurrentSheet();
    const auto& ref = target.at( "reference" ).get_ref<const std::string&>();
    const auto& symbolId = target.at( "symbol_uuid" ).get_ref<const std::string&>();
    const auto& value = target.at( "value" ).get_ref<const std::string&>();
    const auto& library = target.at( "lib_id" ).get_ref<const std::string&>();
    SCH_SYMBOL* found = nullptr;
    for( SCH_ITEM* item : root.screen->Items().OfType( SCH_SYMBOL_T ) )
    {
        auto* symbol = static_cast<SCH_SYMBOL*>( item );
        const bool sameRef = symbol->GetRef( &path, false ).ToStdString( wxConvUTF8 ) == ref;
        const bool sameId = symbol->m_Uuid.AsStdString() == symbolId;
        if( !sameRef && !sameId ) continue;
        if( project || split )
        {
            const auto& instances = symbol->GetInstances();
            if( !sameRef || symbol->GetParent() != root.screen || instances.size() != 1 ) return {};
            const auto& occurrence = instances.front();
            if( occurrence.m_Path != path.Path() || occurrence.m_ProjectName != frame.Schematic().Project().GetProjectName()
                || occurrence.m_Reference.ToStdString( wxConvUTF8 ) != ref || !occurrence.m_Variants.empty()
                || occurrence.m_Unit < 1 || occurrence.m_Unit > symbol->GetUnitCount()
                || occurrence.m_Unit != symbol->GetUnitSelection( &path ) ) return {};
            if( split )
            {
                if( symbol->GetUnitCount() != target.at( "sections" ).get<int>()
                    || !sections.insert( occurrence.m_Unit ).second
                    || symbol->GetValue( false, &path, false ).ToStdString( wxConvUTF8 ) != value
                    || symbol->GetLibId().Format().wx_str().ToStdString( wxConvUTF8 ) != library ) return {};
                // Stored pin UUIDs can be repeated across units. GetPins
                // filters by the displayed unit on the current sheet path.
                const auto& number = target.at( "pin" ).get_ref<const std::string&>();
                const auto& pinId = target.at( "pin_uuid" ).get_ref<const std::string&>();
                bool matched = false;
                for( const auto* pin : symbol->GetPins( &path ) )
                {
                    if( !pin || pin->GetNumber().ToStdString( wxConvUTF8 ) != number ) continue;
                    if( matched || occurrence.m_Unit != unit || pin->GetParentSymbol() != symbol
                        || pin->m_Uuid.AsStdString() != pinId || !pin->IsVisible() ) return {};
                    matched = true;
                }
                if( matched != ( occurrence.m_Unit == unit ) ) return {};
            }
            if( occurrence.m_Unit != unit )
            {
                if( sameId ) return {};
                continue;
            }
        }
        if( found || !sameRef || !sameId
            || symbol->GetValue( false, &path, false ).ToStdString( wxConvUTF8 ) != value
            || symbol->GetLibId().Format().wx_str().ToStdString( wxConvUTF8 ) != library ) return {};
        found = symbol;
    }
    if( !found || ( split && sections.size() != target.at( "sections" ).get<size_t>() ) ) return {};
    if( pad && !split )
    {
        const auto pins = found->GetPins( &path );
        const auto& number = target.at( "pin" ).get_ref<const std::string&>();
        if( found->GetUnitCount() != 1 || number.empty()
            || std::count_if( pins.begin(), pins.end(), [&]( const SCH_PIN* p ){
                return p && p->GetParentSymbol() == found && p->GetNumber().ToStdString( wxConvUTF8 ) == number;
            } ) != 1 ) return {};
    }
    frame.FocusOnItem( found, !project && !split );
    if( project || split )
    {
        auto* view = frame.GetCanvas()->GetView();
        const BOX2I bounds = found->GetBodyAndPinsBoundingBox();
        if( !view || bounds.GetWidth() <= 0 || bounds.GetHeight() <= 0 ) return {};
        const BOX2D gate( VECTOR2D( bounds.GetOrigin() ), VECTOR2D( bounds.GetSize() ) );
        auto nearby = gate;
        nearby.Inflate( std::max( double( schIUScale.mmToIU( 6.35 ) ), 0.5 * std::max( gate.GetWidth(), gate.GetHeight() ) ) );
        // The pane consumes the focus callback once. Leave subsequent pan and zoom to the operator.
        view->SetViewport( nearby );
        const auto visible = view->GetViewport();
        if( !visible.Contains( gate ) || ( visible.GetWidth() > nearby.GetWidth() * 1.25
                                          && visible.GetHeight() > nearby.GetHeight() * 1.25 ) ) return {};
    }
    frame.GetCanvas()->Refresh();
    if( !found->IsBrightened() || frame.GetCurrentSheet().LastScreen() != root.screen
        || frame.IsContentModified() || !Selection( frame ).empty()
        || ( project && !ProjectSourceViewStillMatches( session, root.document ) )
        || ( split && !SavedProjectStillMatches( session, root.document ) ) ) return {};
    auto reference = found->GetRef( &path, project || split );
    if( pad ) reference += wxS( " · pin " ) + wxString::FromUTF8( target.at( "pin" ).get<std::string>() );
    if( project ) reference += wxString::Format( wxS( " (unit %d)" ), unit );
    return reference;
}

inline wxString SaveSchematicIndicatorProjectCopy( SCH_EDIT_FRAME& frame, const PCB_CAPTURE& applied,
        const std::string& after, const std::function<bool()>& stillCurrent )
{
    namespace fs = std::filesystem;
    namespace copy = SCHEMATIC_PROJECT_COPY;
    using SCHEMATIC_INDICATOR_DETAIL::Require;
    const auto root = SCHEMATIC_INDICATOR_DETAIL::Root( frame );
    const fs::path working( root.document.ToStdString( wxConvUTF8 ) );
    const auto original = copy::ExternalSheet( working );
    const auto pins = nlohmann::json::parse( applied.revision.saved );
    const auto sheetName = working.filename().string();
    const auto projectName = working.stem().string() + ".kicad_pro";
    auto verify = [&]{
        const bool passive = applied.appliedValue.has_value();
        Require( stillCurrent() && applied.CanCopySheet( after ) && after != applied.revision.live
                 && ( !passive || pins.contains( working.stem().string() + ".kicad_pcb" )
                                  == !applied.appliedValue->pairedBoardHash.empty() ),
                 "This change is no longer current. Check the open sheet before saving a copy." );
        auto current = CaptureSchematicIndicator( frame, passive ? applied.revision.request : SCHEMATIC_INDICATOR_DETAIL::INSPECT );
        Require( current && current->refusal.empty() && !current->schematicInspectionOnly
                 && ( !passive || current->selectedResistor == applied.selectedResistor )
                 && current->revision.document == applied.revision.document
                 && current->revision.selection == applied.revision.selection && current->revision.live == after
                 && current->revision.saved == applied.revision.saved && current->sourceNotices == applied.sourceNotices,
                 "The sheet, selection, original files or notices changed. Inspect the current design before exporting." );
    };
    verify();
    auto load = [&]{
        copy::FD input( open( working.parent_path().c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
        auto members = copy::PinnedFiles( input.fd, pins );
        copy::CheckDependencies( SCHEMATIC_INDICATOR_DETAIL::Root( frame ), working, members,
                                 applied.appliedValue ? &*applied.appliedValue : nullptr );
        const auto notices = copy::OriginalNotices( original, pins );
        Require( copy::NoticeIdentity( notices ) == applied.sourceNotices,
                 "The original license or notice changed. Reopen the project before exporting." );
        members.insert( notices.begin(), notices.end() );
        members.at( sheetName ) = after;
        if( applied.appliedValue && applied.appliedValue->PairedPower() )
        {
            auto& board = members.at( working.stem().string() + ".kicad_pcb" );
            board = applied.appliedValue->MarkedBoard( board );
            Require( !board.empty(), "The reviewed PCB marking changed. Check the saved pair again." );
        }
        return members;
    };
    const auto members = load();
    fs::path parent;
    {
        wxDirDialog choose( &frame, wxS( "Choose where to create a new project folder" ), wxEmptyString,
                            wxDD_DEFAULT_STYLE | wxDD_DIR_MUST_EXIST );
        if( choose.ShowModal() != wxID_OK )
            return {};
        parent = fs::path( choose.GetPath().ToStdString( wxConvUTF8 ) );
    }
    std::error_code error;
    Require( parent.is_absolute() && fs::canonical( parent, error ) == parent && !error
             && !PROJECT_COPY::Within( parent, working.parent_path().parent_path().parent_path().parent_path() )
             && ( original.empty() || !PROJECT_COPY::Within( parent, original.parent_path() ) ),
             "Choose an existing folder outside the original project and Copperpath’s private editor state." );
    const auto destination = parent / working.stem();
    verify();
    PROJECT_COPY::Publish( destination, members, [&]( int stage ){
        // These are the same complete native sheet bytes used by the checking
        // CLI and read back after Push/Redo. Stock File > Save would also
        // rewrite the private .kicad_pro, invalidating that checked pair.
        if( applied.appliedValue && applied.appliedValue->PairedPower() )
        {
            const auto board = working.stem().string() + ".kicad_pcb";
            Require( PROJECT_COPY::Read( stage, board ) == members.at( board ),
                     "The staged PCB did not match the approved change. No copy was published." );
        }
        Require( PROJECT_COPY::Read( stage, sheetName ) == after && load() == members,
                 "The checked sheet, project, or retained companions changed during export." );
        verify();
    } );
    return wxString::FromUTF8( ( destination / projectName ).string() );
}

inline std::shared_ptr<KIGFX::VIEW_OVERLAY> DrawSchematicIndicator(
        SCH_EDIT_FRAME& frame, KIGFX::VIEW& view, const INDICATOR& plan, const CHECKED_PCB& checked )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    try
    {
        const auto root=Root(frame);
        const auto live=SheetBytes(frame.Schematic(),root);
        if( !live || *live!=checked.before ) return {};
        auto added=Prepare(frame,root,plan.selection,*live,"Indicator "+std::to_string(plan.minMv)+" "
                           +std::to_string(plan.maxMv)+" "+std::to_string(plan.maxUa));
        if( Action(added.plan)!=Action(plan) || Prospective(frame,root,added)!=checked.after ) return {};
        const auto& bounds = plan.inkBounds;
        const VECTOR2D size( bounds[2] - bounds[0], bounds[3] - bounds[1] );
        const BOX2D ink( VECTOR2D( bounds[0], bounds[1] ), size );
        const BOX2D visible = view.GetViewport();
        if( size.x <= 0 || size.y <= 0 || visible.GetWidth() <= 0 || visible.GetHeight() <= 0 )
            return {};
        if( !visible.Contains( ink ) )
        {
            // The editor may have opened zoomed to the old symbols. Frame the checked
            // additions once, preserving the current scale if they already fit at it.
            BOX2D framed = ink;
            framed.Inflate( std::max( size.x, size.y ) * 0.10 );
            if( framed.GetWidth() <= visible.GetWidth() && framed.GetHeight() <= visible.GetHeight() )
                view.SetCenter( framed.Centre() );
            else
                view.SetViewport( framed );
            if( !view.GetViewport().Contains( ink ) )
                return {};
        }
        auto overlay=std::make_shared<PREVIEW>(std::move(added));
        view.Add(overlay.get());
        view.Update(overlay.get());
        return overlay;
    }
    catch( ... ) { return {}; }
}

inline APPLY_RESULT ApplySchematicIndicator( SCH_EDIT_FRAME& frame, const INDICATOR& plan,
                                            const PCB_CAPTURE& captured, const CHECKED_PCB& checked )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    bool pushed=false;
    try
    {
        auto fresh=CaptureSchematicIndicator(frame,captured.revision.request);
        if( !fresh || !(fresh->revision==captured.revision) || fresh->structuredRequest!=captured.structuredRequest
            || captured.proposedSheet!=checked.after || fresh->proposedSheet!=checked.after
            || captured.revision.live!=checked.before || plan.selection!=captured.revision.selection )
            return APPLY_RESULT::REFUSED;
        const auto root=Root(frame);
        auto added=Prepare(frame,root,plan.selection,checked.before,captured.revision.request);
        if( Action(added.plan)!=Action(plan) || Prospective(frame,root,added)!=checked.after )
            return APPLY_RESULT::REFUSED;
        const int undo=frame.GetUndoCommandCount(), redo=frame.GetRedoCommandCount();
        const wxString description=wxS("Copperpath checked indicator circuit");
        auto matches=[&](const std::string& bytes){
            auto now=CaptureSchematicIndicator(frame,INSPECT);
            return now && now->revision.document==captured.revision.document && now->revision.saved==captured.revision.saved
                   && now->sourceNotices==captured.sourceNotices
                   && now->revision.selection==captured.revision.selection && now->revision.live==bytes;
        };
        SCH_COMMIT commit(&frame);
        try
        {
            auto* view=frame.GetCanvas()->GetView();
            for( auto& item : added.items )
            {
                // Pre-register the native rollback while ownership is still local.
                // Revert removes every staged item from both screen and view.
                commit.Added(item.get(),root.screen);
                root.screen->Append(item.get());
                view->Add(item.get());
            }
            if( !commit.Empty() && matches(checked.after) )
            {
                pushed=true;
                for( auto& item : added.items ) item.release();
                commit.Push(description);
                const int limit=frame.GetMaxUndoItems();
                return matches(checked.after) && frame.GetUndoCommandCount()==(limit>0 && undo>=limit ? limit : undo+1)
                       && frame.GetRedoCommandCount()==0 && frame.GetUndoActionDescription()==description
                       ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
            }
        }
        catch( ... ) { if(pushed) return APPLY_RESULT::UNCERTAIN; }
        try
        {
            commit.Revert();
            for( const auto& item : added.items )
                if( root.screen->CheckIfOnDrawList(item.get()) )
                {
                    // A partially reverted screen still owns this item. Leave it
                    // intact rather than freeing an object referenced by KiCad.
                    for( auto& owned : added.items )
                        if( root.screen->CheckIfOnDrawList(owned.get()) ) owned.release();
                    return APPLY_RESULT::UNCERTAIN;
                }
            return matches(checked.before) && frame.GetUndoCommandCount()==undo && frame.GetRedoCommandCount()==redo
                   ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
        }
        catch( ... )
        {
            for( auto& item : added.items )
                if( root.screen->CheckIfOnDrawList(item.get()) ) item.release();
            return APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... ) { return pushed ? APPLY_RESULT::UNCERTAIN : APPLY_RESULT::REFUSED; }
}

inline APPLY_RESULT ApplySchematicCircuitEdit( SCH_EDIT_FRAME& frame, const EDIT& edit,
                                                const PCB_CAPTURE& captured, const CHECKED_PCB& checked )
{
    using namespace SCHEMATIC_INDICATOR_DETAIL;
    if( const auto* circuit = std::get_if<INDICATOR>( &edit ) )
        return ApplySchematicIndicator( frame, *circuit, captured, checked );
    const auto* change = std::get_if<PASSIVE_CHANGE>( &edit );
    if( !change || !change->Matches( captured.revision ) || change->reference != captured.selectedResistor
        || captured.schematicInspectionOnly || checked.before != captured.revision.live
        || checked.after.empty()
        || !DigestMatches( checked.after, change->candidateHash ) )
        return APPLY_RESULT::REFUSED;
    try
    {
        if( checked.request != ValueRequest( captured, change->rangeQuestion ) )
            return APPLY_RESULT::REFUSED;
        const auto now = CaptureSchematicIndicator( frame, captured.revision.request );
        if( !now || now->revision != captured.revision || now->structuredRequest != captured.structuredRequest
            || ValueRequest( *now, change->rangeQuestion ) != checked.request
            || now->sourceNotices != captured.sourceNotices || now->selectedResistor != change->reference )
            return APPLY_RESULT::REFUSED;
        const auto root = Root( frame );
        if( SupplyBandQuestion( change->rangeQuestion ) || !PowerTrialPercent( change->rangeQuestion ).empty() )
        {
            namespace copy = SCHEMATIC_PROJECT_COPY;
            const std::filesystem::path sheet( root.document.ToStdString( wxConvUTF8 ) );
            copy::FD dir( open( sheet.parent_path().c_str(), O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC ) );
            copy::CheckDependencies( root, sheet, copy::PinnedFiles( dir.fd, nlohmann::json::parse( now->revision.saved ) ), change );
        }
        auto* tool = frame.GetToolManager()->GetTool<SCH_SELECTION_TOOL>();
        if( !tool || SelectedPassive( *tool, IsCapacitorChange( captured.revision.request ) ).ToStdString( wxConvUTF8 ) != change->reference )
            return APPLY_RESULT::REFUSED;
        auto* symbol = dynamic_cast<SCH_SYMBOL*>( tool->GetSelection().Front() );
        if( !symbol || !symbol->IsSelected() || symbol->m_Uuid.AsStdString() != change->symbol || symbol->IsLocked()
            || symbol->GetParentGroup() || symbol->IsNew() || symbol->IsMoving()
            || symbol->GetParent() != root.screen || !root.screen->CheckIfOnDrawList( symbol )
            || symbol->GetInstances().size() != 1 || symbol->GetUnitCount() != 1 )
            return APPLY_RESULT::REFUSED;
        const auto& instance = symbol->GetInstances().front();
        const SCH_SHEET_PATH path = frame.GetCurrentSheet();
        if( instance.m_Path != path.Path() || instance.m_Unit != 1
            || instance.m_Reference.ToStdString( wxConvUTF8 ) != change->reference
            || !instance.m_Variants.empty() || instance.m_ProjectName != frame.Schematic().Project().GetProjectName() )
            return APPLY_RESULT::REFUSED;
        SCH_FIELD* value = nullptr;
        for( auto& field : symbol->GetFields() )
        {
            if( field.GetId() != FIELD_T::VALUE ) continue;
            if( value || !field.IsVisible() || field.IsPrivate() || field.IsMoving() || field.IsNameShown()
                || field.GetParent() != symbol || field.GetParentGroup() || field.HasTextVars()
                || field.HasHyperlink() || field.GetText().ToStdString( wxConvUTF8 ) != change->previous
                || field.GetShownText( &path, true ) != field.GetText() )
                return APPLY_RESULT::REFUSED;
            value = &field;
        }
        auto image = SCHEMATIC_TRANSACTION_DETAIL::UndoImage( *symbol );
        if( !value || !image || !frame.GetCanvas() || !frame.GetCanvas()->GetView()
            || !frame.GetCanvas()->GetView()->IsLayerVisible( value->GetLayer() ) ) return APPLY_RESULT::REFUSED;
        return CommitSchematicField( frame, symbol, root.screen, std::move( image ), checked,
                IsCapacitorChange( captured.revision.request ) ? wxS( "Copperpath capacitor value" ) : wxS( "Copperpath resistor value" ),
                [&]{ value->SetText( wxString::FromUTF8( change->proposed ) ); },
                [&]( const std::string& expected ){
                    const auto fresh = CaptureSchematicIndicator( frame, captured.revision.request );
                    return fresh && fresh->revision.document == captured.revision.document
                        && fresh->revision.saved == captured.revision.saved && fresh->sourceNotices == captured.sourceNotices
                        && fresh->revision.live == expected;
                } );
    }
    catch( ... ) { return APPLY_RESULT::REFUSED; }
}
} // namespace COPPERPATH_NATIVE
