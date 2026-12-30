// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include "copperpath_native_pane.h"
#include "copperpath_schematic_capture.h"

#include <cerrno>
#include <cstdio>
#include <dirent.h>
#include <fcntl.h>
#include <filesystem>
#include <memory>
#include <set>
#include <string_view>
#include <sys/stat.h>
#include <type_traits>
#include <unistd.h>

#include <erc/erc_settings.h>
#include <netclass.h>
#include <project/component_class_settings.h>
#include <project/net_settings.h>
#include <project/project_file.h>
#include <sch_commit.h>
#include <sch_io/kicad_sexpr/sch_io_kicad_sexpr.h>
#include <sch_pin.h>
#include <schematic_settings.h>

namespace COPPERPATH_NATIVE
{
inline constexpr char SCHEMATIC_RIGHT_REQUEST[] = "Move J1 Reference right by 0.5 mm";

namespace SCHEMATIC_TRANSACTION_DETAIL
{
inline constexpr char PROJECT_NAME[] = "owned-placement-ordinary";
inline constexpr char SHEET_ID[] = "25adc561-9f83-5f0d-a226-172407434622";
inline constexpr char SYMBOL_ID[] = "1b153835-a578-5e27-a2af-f44212b0630c";
// J1's Reference position in the hash-pinned original root sheet.
inline constexpr std::array<int, 2> SOURCE_ANCHOR{ 406400, 406400 };
inline constexpr int MAX_OFFSET = schIUScale.mmToIU( 0.5 );
inline constexpr std::size_t FILE_LIMIT = 512 * 1024;

inline std::optional<int> RequestedOffset( std::string_view aRequest )
{
    constexpr std::string_view prefix = "Move J1 Reference right by 0.";
    constexpr std::string_view unit = " mm";
    if( aRequest.size() <= prefix.size() + unit.size()
        || aRequest.size() > prefix.size() + 4 + unit.size()
        || aRequest.substr( 0, prefix.size() ) != prefix
        || aRequest.substr( aRequest.size() - unit.size() ) != unit )
        return std::nullopt;

    auto digits = aRequest.substr( prefix.size(), aRequest.size() - prefix.size() - unit.size() );
    int offset = 0, place = schIUScale.IU_PER_MM / 10;
    for( char digit : digits )
    {
        if( digit < '0' || digit > '9' )
            return std::nullopt;
        offset += ( digit - '0' ) * place;
        place /= 10;
    }
    return offset > 0 && offset <= MAX_OFFSET ? std::optional<int>( offset ) : std::nullopt;
}

// Constructed only by explicit capture after proving the active private trial document.
// Diagnostic keys are adapter literals; project/field text never reaches the log or the pane.
class CAPTURE_CHECKS
{
public:
    explicit CAPTURE_CHECKS( const char* aMessage, bool aInspectRules = false ) :
            m_message( aMessage ), m_inspectRules( aInspectRules )
    {
        wxString writes, readback;
        m_trace = wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_WRITES" ), &writes ) && writes == wxS( "1" )
                  && wxGetEnv( wxS( "COPPERPATH_NATIVE_PROOF_READBACK" ), &readback ) && readback == wxS( "1" );
    }

    [[noreturn]] void Refuse( const std::string& aKey, const std::string& aExpected = {},
                             const std::string& aObserved = {} ) const
    {
        if( m_trace )
            std::fprintf( stderr, "Copperpath schematic capture refused [%s] expected=%s observed=%s\n",
                          aKey.c_str(), aExpected.c_str(), aObserved.c_str() );
        if( m_inspectRules )
        {
            if( aKey == "nets.patterns" )
                throw CAPTURE_REFUSAL( "This project uses net class patterns. Trace its connections with KiCad’s Highlight Net." );
            if( aKey.starts_with( "nets." ) || aKey == "baseline.net_settings" )
                throw CAPTURE_REFUSAL( "The open net classes could not be verified. Check Net Classes in Schematic Setup and reopen the saved project." );
            if( aKey.starts_with( "erc." ) || aKey == "baseline.erc" )
                throw CAPTURE_REFUSAL( "The open electrical rules could not be verified. Check Schematic Setup and run KiCad’s Electrical Rules Checker." );
            if( aKey.starts_with( "legacy." ) || aKey.starts_with( "project.root" ) || aKey == "baseline.root_count" )
                throw CAPTURE_REFUSAL( "This sheet could not be matched to the saved root. Open a single-sheet project with its matching project file." );
        }
        throw CAPTURE_REFUSAL( m_message );
    }

    void Require( bool aMatched, const char* aKey ) const
    {
        if( !aMatched )
            Refuse( aKey );
    }

    template<typename T>
    void Equal( const std::string& aKey, const T& aExpected, const T& aObserved ) const
    {
        if( aExpected == aObserved )
            return;
        if constexpr( std::is_integral_v<T> || std::is_enum_v<T> )
            Refuse( aKey, std::to_string( static_cast<long long>( aExpected ) ),
                    std::to_string( static_cast<long long>( aObserved ) ) );
        else if constexpr( std::is_same_v<T, std::optional<int>> )
            Refuse( aKey, aExpected ? std::to_string( *aExpected ) : "absent",
                    aObserved ? std::to_string( *aObserved ) : "absent" );
        else if constexpr( std::is_same_v<T, wxString> )
            Refuse( aKey, Sha256Hex( aExpected.ToStdString( wxConvUTF8 ) ),
                    Sha256Hex( aObserved.ToStdString( wxConvUTF8 ) ) );
        else
            Refuse( aKey );
    }

private:
    const char* m_message;
    bool m_inspectRules;
    bool m_trace;
};

struct ROOT
{
    wxString   document;
    SCH_SHEET* sheet;
    SCH_SCREEN* screen;

    std::string Identity() const
    {
        return document.ToStdString( wxConvUTF8 ) + "@"
               + std::to_string( reinterpret_cast<std::uintptr_t>( screen ) );
    }
};

inline std::optional<ROOT> CurrentRoot( SCH_EDIT_FRAME& aFrame, wxString& aDocument )
{
    aDocument.clear();
    if( !wxIsMainThread() || aFrame.IsBeingDeleted() )
        return std::nullopt;

    const SCHEMATIC& schematic = aFrame.Schematic();
    if( !schematic.IsValid() || !schematic.HasHierarchy() )
        return std::nullopt;

    const SCH_SHEET_PATH path = aFrame.GetCurrentSheet();
    auto* sheet = path.Last();
    auto* screen = path.LastScreen();
    if( !sheet || !screen )
        return std::nullopt;

    const auto& project = schematic.Project();
    aDocument = project.AbsolutePath( screen->GetFileName() );
    wxString expected, session;
    if( !wxGetEnv( wxS( "COPPERPATH_NATIVE_DOCUMENT" ), &expected ) || aDocument != expected
        || !wxGetEnv( wxS( "COPPERPATH_NATIVE_SESSION" ), &session ) || session.empty() )
        return std::nullopt;

    wxFileName owned( wxFileName::DirName( session ) );
    owned.AppendDir( wxS( "inspection" ) );
    owned.SetName( PROJECT_NAME );
    owned.SetExt( wxS( "kicad_sch" ) );
    if( !owned.IsAbsolute() || owned.GetFullPath() != expected )
        return std::nullopt;
    owned.SetExt( wxS( "kicad_pro" ) );
    if( project.GetProjectFullName() != owned.GetFullPath() || project.GetProjectName() != PROJECT_NAME
        || sheet != schematic.GetTopLevelSheet( 0 ) || schematic.GetTopLevelSheet( 1 )
        || screen->GetParent() != &schematic || sheet->GetScreen() != screen || screen->HasSheets()
        || sheet->m_Uuid.AsStdString() != SHEET_ID || screen->GetUuid() != sheet->m_Uuid
        || path.Path().size() != 1 || path.Path().front() != sheet->m_Uuid
        || !schematic.GetCurrentVariant().empty() || screen->Items().size() > 128 )
        return std::nullopt;

    return ROOT{ aDocument, sheet, screen };
}

struct TARGET
{
    SCH_SYMBOL* symbol;
    SCH_FIELD* reference;
};

// Resolve the selection pointer against items owned by this screen before dereferencing it.
// The mutable GetField(FIELD_T) creates a missing field. Walk the existing vector instead.
inline std::optional<TARGET> SelectedTarget( SCH_EDIT_FRAME& aFrame, const ROOT& aRoot )
{
    auto* tools = aFrame.GetToolManager();
    auto* tool = tools ? tools->GetTool<SCH_SELECTION_TOOL>() : nullptr;
    auto* canvas = aFrame.GetCanvas();
    if( !tool || tool->GetEnteredGroup() || !canvas || !canvas->GetView()
        || ( tools->GetCurrentTool() && tools->GetCurrentTool() != tool ) )
        return std::nullopt;
    const auto& selection = tool->GetSelection();
    if( selection.Size() != 1 || selection.IsHover() )
        return std::nullopt;

    const EDA_ITEM* selected = selection.Front();
    const SCH_SHEET_PATH path = aFrame.GetCurrentSheet();
    std::optional<TARGET> target;
    for( SCH_ITEM* item : aRoot.screen->Items() )
    {
        if( !item || item->Type() != SCH_SYMBOL_T )
            continue;
        auto* symbol = static_cast<SCH_SYMBOL*>( item );
        const auto& instances = symbol->GetInstances();
        if( instances.size() != 1 )
            return std::nullopt;
        const auto& instance = instances.front();
        if( instance.m_Reference.CmpNoCase( wxS( "J1" ) ) != 0 && symbol->m_Uuid.AsStdString() != SYMBOL_ID )
            continue;

        if( target || instance.m_Reference != wxS( "J1" ) || symbol->m_Uuid.AsStdString() != SYMBOL_ID
            || instance.m_Path != path.Path() || instance.m_ProjectName != PROJECT_NAME
            || instance.m_Unit != 1 || symbol->GetUnitCount() != 1 || !instance.m_Variants.empty()
            || symbol->GetLibId().Format().wx_str() != wxS( "OwnedPlacement:Dual" )
            || symbol->GetTransform() != TRANSFORM() || symbol->GetFieldsAutoplaced() != AUTOPLACE_NONE
            || symbol->GetParent() != aRoot.screen || symbol->IsLocked() || symbol->GetParentGroup()
            || symbol->IsMoving() || symbol->IsNew() || symbol->GetFields().size() > 64 )
            return std::nullopt;
        SCH_FIELD* field = nullptr;
        for( SCH_FIELD& existing : symbol->GetFields() )
        {
            if( existing.GetId() != FIELD_T::REFERENCE )
                continue;
            if( field )
                return std::nullopt;
            field = &existing;
        }
        if( !field || ( selected != symbol && selected != field ) || !selected->IsSelected()
            || field->GetParent() != symbol || field->GetParentGroup() || field->IsMoving()
            || field->IsPrivate() || !field->IsVisible() || field->IsNameShown() || field->HasTextVars()
            || field->GetText() != wxS( "J1" ) || field->GetShownText( &path, true ) != wxS( "J1" )
            || !canvas->GetView()->IsLayerVisible( field->GetLayer() ) )
            return std::nullopt;
        target = TARGET{ symbol, field };
    }
    return target;
}

// Check both the file descriptor and its directory entry. All three source pins must
// agree with the independent detached worker, including when only a readback is requested.
inline bool SameFile( const struct stat& a, const struct stat& b )
{
    if( a.st_dev != b.st_dev || a.st_ino != b.st_ino || a.st_mode != b.st_mode
        || a.st_uid != b.st_uid || a.st_nlink != b.st_nlink || a.st_size != b.st_size
        || a.st_mtime != b.st_mtime || a.st_ctime != b.st_ctime )
        return false;
#if defined( __APPLE__ )
    return a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec;
#else
    return a.st_mtim.tv_nsec == b.st_mtim.tv_nsec && a.st_ctim.tv_nsec == b.st_ctim.tv_nsec;
#endif
}

inline std::optional<std::string> ReadFile( int aDirectory, const char* aName )
{
    const int fd = openat( aDirectory, aName, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW );
    if( fd < 0 )
        return std::nullopt;
    std::unique_ptr<FILE, decltype( &fclose )> file( fdopen( fd, "rb" ), &fclose );
    if( !file )
    {
        close( fd );
        return std::nullopt;
    }
    struct stat before{}, after{}, entry{};
    if( fstat( fd, &before ) || !S_ISREG( before.st_mode ) || before.st_nlink != 1
        || before.st_size <= 0 || before.st_size > static_cast<off_t>( FILE_LIMIT ) )
        return std::nullopt;
    std::string bytes( static_cast<std::size_t>( before.st_size ), '\0' );
    if( fread( bytes.data(), 1, bytes.size(), file.get() ) != bytes.size()
        || fgetc( file.get() ) != EOF || ferror( file.get() ) || fstat( fd, &after )
        || fstatat( aDirectory, aName, &entry, AT_SYMLINK_NOFOLLOW )
        || !SameFile( before, after ) || !SameFile( before, entry ) )
        return std::nullopt;
    return bytes;
}

struct SAVED_PROJECT
{
    std::string hashes;
    nlohmann::json project;
};

inline SAVED_PROJECT SavedProject( const ROOT& aRoot )
{
    const CAPTURE_CHECKS check( "The saved trial files could not be verified. Reopen an intact prepared project." );
    static const std::map<std::string, std::string> pins{
        { "owned-placement-ordinary.kicad_sch", "79ed76c28d7969535966d52c89d22ab9786a2be5f97418b9f7aefda6a1e64c9c" },
        { "owned-placement-ordinary.kicad_pro", "12b6713ee09ebd4345efa3fc2841c4879af6c3085b1a7c0cd3153aefdb0e9989" },
        { "owned-placement-ordinary.kicad_pcb", "3b70e68cd1ebdc81e5e747efad5a2b2f95c5946aa150f1c98922fc2abb325068" }
    };
    const std::filesystem::path path( aRoot.document.ToStdString( wxConvUTF8 ) );
    std::error_code ec;
    check.Require( path.is_absolute() && std::filesystem::canonical( path, ec ) == path && !ec,
                   "source.canonical_path" );
    const auto parent = path.parent_path();
    std::unique_ptr<DIR, decltype( &closedir )> dir( opendir( parent.c_str() ), &closedir );
    check.Require( bool( dir ), "source.open_directory" );
    const int fd = dirfd( dir.get() );
    struct stat initial{}, final{};
    check.Require( fstat( fd, &initial ) == 0 && S_ISDIR( initial.st_mode )
                   && initial.st_uid == getuid() && !( initial.st_mode & 0077 ), "source.private_directory" );

    nlohmann::json result = nlohmann::json::object();
    nlohmann::json project;
    while( true )
    {
        errno = 0;
        const dirent* entry = readdir( dir.get() );
        if( !entry )
        {
            check.Require( errno == 0, "source.directory_listing" );
            break;
        }
        const std::string name( entry->d_name );
        if( name == "." || name == ".." )
            continue;
        if( name.starts_with( "~" ) && name.ends_with( ".lck" ) && name.size() > 5
            && pins.contains( name.substr( 1, name.size() - 5 ) ) )
        {
            struct stat lock{};
            check.Require( fstatat( fd, name.c_str(), &lock, AT_SYMLINK_NOFOLLOW ) == 0
                           && S_ISREG( lock.st_mode ), "source.lock_type" );
            continue;
        }
        const auto expected = pins.find( name );
        check.Require( expected != pins.end() || name == "owned-placement-ordinary.kicad_prl", "source.extra_entry" );
        const auto bytes = ReadFile( fd, name.c_str() );
        if( !bytes )
            check.Refuse( "source.read." + name ); // name is now one of the four fixed names.
        const std::string digest = Sha256Hex( *bytes );
        check.Require( digest.size() == 64, "source.sha256" );
        if( expected != pins.end() && digest != expected->second )
            check.Refuse( "source.sha256." + name, expected->second, digest );
        if( name == "owned-placement-ordinary.kicad_pro" || expected == pins.end() )
        {
            auto data = nlohmann::json::parse( *bytes, nullptr, false );
            if( !data.is_object() )
                check.Refuse( "source.json." + name );
            if( expected != pins.end() )
                project = std::move( data );
        }
        result[name] = digest;
    }
    check.Require( lstat( parent.c_str(), &final ) == 0 && SameFile( initial, final ), "source.directory_changed" );
    for( const auto& [name, hash] : pins )
    {
        if( !result.contains( name ) )
            check.Refuse( "source.missing." + name );
    }
    return { result.dump(), std::move( project ) };
}

// Use a separate native interpretation of the authenticated bytes. A live project
// formatter would Store() its parameters and nested settings back into the editor.
// The comparison object never has a settings manager, project owner, file load or save.
inline void CheckRules( const SCHEMATIC& aSchematic, const nlohmann::json& aSaved,
                        const std::string& aRootUuid = SHEET_ID, bool* aInspectionOnly = nullptr )
{
    const CAPTURE_CHECKS check( aInspectionOnly ? "Copperpath could not match this project's saved settings to the open sheet. Use KiCad’s Highlight Net to trace the pins directly."
                                                : "The open schematic settings could not be matched to the saved project. Check its settings before proposing a change.",
                                aInspectionOnly != nullptr );
    PROJECT_FILE expected( wxS( "owned-placement-ordinary.kicad_pro" ) );
    expected.SetReadOnly( true );
    for( const auto& [key, value] : aSaved.items() )
        expected.Set<nlohmann::json>( key, value );
    expected.Load();
    check.Require( expected.m_NetSettings->LoadFromFile(), "baseline.net_settings" );
    const bool classSettings = expected.m_ComponentClassSettings->LoadFromFile();
    // Older projects omit this block. The stock nested loader has still loaded its defaults.
    // All live assignments are compared below. This compatibility path cannot authorize edits.
    if( !classSettings && aInspectionOnly && !aSaved.contains( "component_class_settings" ) )
        *aInspectionOnly = true;
    else
        check.Require( classSettings, "baseline.component_classes" );

    // NESTED_SETTINGS::LoadFromFile reads only the supplied parent's in-memory JSON.
    // The authenticated fixture omits "erc" and its schematic block predates the
    // nested meta.version. The native loader still calls Load() for both cases.
    ERC_SETTINGS expectedErc( &expected, "erc" );
    const bool ercRead = expectedErc.LoadFromFile();
    check.Require( ercRead || !aSaved.contains( "erc" ), "baseline.erc" );
    SCHEMATIC_SETTINGS expectedSch( &expected, "schematic" );
    const bool schRead = expectedSch.LoadFromFile();
    check.Require( schRead || !aSaved.contains( "schematic" ) || ( aSaved.at( "schematic" ).is_object()
                               && !aSaved.at( "schematic" ).contains( "meta" ) ), "baseline.schematic" );

    PROJECT_FILE& project = aSchematic.Project().GetProjectFile();
    const auto* erc = project.m_ErcSettings;
    const auto* sch = project.m_SchematicSettings;
    const auto& classes = project.m_ComponentClassSettings;
    const auto& nets = project.m_NetSettings;
    const auto& sheets = project.GetTopLevelSheets();
    const auto& storedSheets = expected.GetTopLevelSheets();
    check.Require( erc && sch && classes && nets, "rules.settings_available" );
    check.Require( !project.m_BoardSettings, "rules.board_editor_settings_present" );
    if( aInspectionOnly && storedSheets.empty() && aSaved.contains( "schematic" )
        && aSaved.at( "schematic" ).is_object() && !aSaved.at( "schematic" ).contains( "top_level_sheets" ) )
    {
        // PROJECT_FILE::LoadFromFile names a legacy single root after its project. Our comparison
        // object deliberately has no live PROJECT owner. Authenticate the old root as well.
        const auto name = aSchematic.Project().GetProjectName();
        check.Require( aSaved.contains( "sheets" ) && aSaved.at( "sheets" ).is_array()
                       && aSaved.at( "sheets" ).size() == 1, "legacy.root_count" );
        const auto& old = aSaved.at( "sheets" ).front();
        check.Require( old.is_array() && old.size() == 2 && old.at(0) == aRootUuid && old.at(1).is_string()
                       && sheets.size() == 1 && sheets.front().filename == name + wxS( ".kicad_sch" )
                       && sheets.front().name == name && ( sheets.front().uuid == niluuid
                               || sheets.front().uuid.AsStdString() == aRootUuid ), "legacy.root_identity" );
        *aInspectionOnly = true;
    }
    else
    {
        check.Require( storedSheets.size() == 1, "baseline.root_count" );
        check.Equal( "project.root_count", storedSheets.size(), sheets.size() );
        check.Equal( "project.root_file", storedSheets.front().filename, sheets.front().filename );
        check.Equal( "project.root_name", storedSheets.front().name, sheets.front().name );
        check.Require( sheets.front().uuid == storedSheets.front().uuid
                       || ( storedSheets.front().uuid == niluuid && sheets.front().uuid.AsStdString() == aRootUuid ),
                       "project.root_uuid" );
    }
    check.Equal( "project.text_variables", expected.m_TextVars, project.m_TextVars );
    check.Equal( "project.bus_aliases", expected.m_BusAliases, project.m_BusAliases );
    check.Equal( "project.legacy_lib_dir", expected.m_LegacyLibDir, project.m_LegacyLibDir );
    check.Equal( "project.legacy_lib_names", expected.m_LegacyLibNames, project.m_LegacyLibNames );
    check.Equal( "project.pinned_symbol_libs", expected.m_PinnedSymbolLibs, project.m_PinnedSymbolLibs );
    check.Equal( "project.pinned_footprint_libs", expected.m_PinnedFootprintLibs, project.m_PinnedFootprintLibs );
    check.Equal( "project.pinned_design_block_libs", expected.m_PinnedDesignBlockLibs, project.m_PinnedDesignBlockLibs );
    check.Equal( "project.equivalence_files", expected.m_EquivalenceFiles, project.m_EquivalenceFiles );
    check.Equal( "schematic.variants", expectedSch.m_VariantDescriptions, sch->m_VariantDescriptions );
    check.Equal( "schematic.connection_grid_iu", expectedSch.m_ConnectionGridSize, sch->m_ConnectionGridSize );
    check.Equal( "erc.exclusions", expectedErc.m_ErcExclusions, erc->m_ErcExclusions );
    check.Equal( "erc.exclusion_comments", expectedErc.m_ErcExclusionComments, erc->m_ErcExclusionComments );
    check.Equal( "erc.severity_count", expectedErc.m_ERCSeverities.size(), erc->m_ERCSeverities.size() );
    for( const auto& [code, severity] : expectedErc.m_ERCSeverities )
    {
        const auto found = erc->m_ERCSeverities.find( code );
        if( found == erc->m_ERCSeverities.end() || found->second != severity )
            check.Refuse( "erc.severity." + std::to_string( code ), std::to_string( static_cast<int>( severity ) ),
                          found == erc->m_ERCSeverities.end() ? "absent" : std::to_string( static_cast<int>( found->second ) ) );
    }
    check.Equal( "erc.sorting", expectedErc.GetERCSortingMetric(), erc->GetERCSortingMetric() );

    for( int i = 0; i < ELECTRICAL_PINTYPES_TOTAL; ++i )
    {
        const auto type = static_cast<ELECTRICAL_PINTYPE>( i );
        if( expectedErc.GetPinTypeWeight( type ) != erc->GetPinTypeWeight( type ) )
            check.Equal( "erc.pin_weight." + std::to_string( i ),
                         expectedErc.GetPinTypeWeight( type ), erc->GetPinTypeWeight( type ) );
        for( int j = 0; j < ELECTRICAL_PINTYPES_TOTAL; ++j )
        {
            if( expectedErc.GetPinMapValue( i, j ) != erc->GetPinMapValue( i, j ) )
                check.Equal( "erc.pin_conflict." + std::to_string( i ) + "." + std::to_string( j ),
                             expectedErc.GetPinMapValue( i, j ), erc->GetPinMapValue( i, j ) );
        }
    }
    const auto& storedClasses = expected.m_ComponentClassSettings;
    const auto& storedNets = expected.m_NetSettings;
    check.Equal( "classes.by_sheet", storedClasses->GetEnableSheetComponentClasses(), classes->GetEnableSheetComponentClasses() );
    check.Equal( "classes.assignments", storedClasses->GetComponentClassAssignments(), classes->GetComponentClassAssignments() );
    const auto& named = storedNets->GetNetclasses();
    const auto& current = nets->GetNetclasses();
    check.Require( storedNets->GetNetclassPatternAssignments().empty()
                   && nets->GetNetclassPatternAssignments().empty(), "nets.patterns" );
    check.Equal( "nets.named_classes", named.size(), current.size() );
    check.Equal( "nets.label_assignments", storedNets->GetNetclassLabelAssignments(), nets->GetNetclassLabelAssignments() );
    check.Equal( "nets.color_assignments", storedNets->GetNetColorAssignments(), nets->GetNetColorAssignments() );

    // The native equality operator compares constituent pointers. Compare the explicit
    // class definitions instead, independently loaded from the authenticated project.
    auto compareClass = [&check]( const auto& base, const auto& live )
    {
        check.Require( base && live, "nets.available" );
        check.Equal( "nets.default", base->IsDefault(), live->IsDefault() );
        check.Equal( "nets.name", base->GetName(), live->GetName() );
        check.Equal( "nets.priority", base->GetPriority(), live->GetPriority() );
        check.Equal( "nets.description", base->GetDescription(), live->GetDescription() );
        check.Equal( "nets.tuning_profile", base->GetTuningProfile(), live->GetTuningProfile() );
        check.Equal( "nets.clearance", base->GetClearanceOpt(), live->GetClearanceOpt() );
        check.Equal( "nets.track_width", base->GetTrackWidthOpt(), live->GetTrackWidthOpt() );
        check.Equal( "nets.via_size", base->GetViaDiameterOpt(), live->GetViaDiameterOpt() );
        check.Equal( "nets.via_drill", base->GetViaDrillOpt(), live->GetViaDrillOpt() );
        check.Equal( "nets.microvia_size", base->GetuViaDiameterOpt(), live->GetuViaDiameterOpt() );
        check.Equal( "nets.microvia_drill", base->GetuViaDrillOpt(), live->GetuViaDrillOpt() );
        check.Equal( "nets.diff_pair_width", base->GetDiffPairWidthOpt(), live->GetDiffPairWidthOpt() );
        check.Equal( "nets.diff_pair_gap", base->GetDiffPairGapOpt(), live->GetDiffPairGapOpt() );
        check.Equal( "nets.diff_pair_via_gap", base->GetDiffPairViaGapOpt(), live->GetDiffPairViaGapOpt() );
        check.Equal( "nets.wire_width", base->GetWireWidthOpt(), live->GetWireWidthOpt() );
        check.Equal( "nets.bus_width", base->GetBusWidthOpt(), live->GetBusWidthOpt() );
        check.Equal( "nets.line_style", base->GetLineStyleOpt(), live->GetLineStyleOpt() );
        check.Equal( "nets.pcb_color", base->GetPcbColor( true ), live->GetPcbColor( true ) );
        check.Equal( "nets.schematic_color", base->GetSchematicColor( true ), live->GetSchematicColor( true ) );
    };

    const auto& defaults = storedNets->GetDefaultNetclass();
    compareClass( defaults, nets->GetDefaultNetclass() );
    if( named.empty() )
        return;

    // Never use the extended match to grant edit authority. KiCad indexes classes by
    // name and replaces earlier definitions. Account for each raw entry exactly once.
    check.Require( aInspectionOnly && aSaved.contains( "net_settings" )
                   && aSaved.at( "net_settings" ).contains( "classes" ), "nets.inspection_only" );
    *aInspectionOnly = true;
    const auto& definitions = aSaved.at( "net_settings" ).at( "classes" );
    check.Require( definitions.is_array() && definitions.size() == named.size() + 1, "nets.definitions" );
    std::set<std::string> names;
    for( const auto& entry : definitions )
        check.Require( entry.contains( "name" ) && entry.at( "name" ).is_string()
                       && names.insert( entry.at( "name" ).get<std::string>() ).second, "nets.unique" );

    auto explicitClass = []( const auto& cls )
    {
        return cls && cls->GetConstituentOwners().empty() && cls->GetConstituentNetclasses().size() == 1
               && cls->GetConstituentNetclasses().front() == cls.get();
    };
    check.Require( defaults->IsDefault() && explicitClass( defaults ) && explicitClass( nets->GetDefaultNetclass() )
                   && names.erase( defaults->GetName().ToStdString( wxConvUTF8 ) ), "nets.default_identity" );
    for( const auto& [name, base] : named )
    {
        const auto found = current.find( name );
        check.Require( !name.empty() && names.erase( name.ToStdString( wxConvUTF8 ) )
                       && explicitClass( base ) && !base->IsDefault() && base->GetName() == name
                       && found != current.end() && explicitClass( found->second ), "nets.identity" );
        compareClass( base, found->second );
    }
    check.Require( names.empty(), "nets.coverage" );
}

inline std::optional<std::string> SheetBytes( const SCHEMATIC& aSchematic, const ROOT& aRoot )
{
    SCHEMATIC_CAPTURE_DETAIL::SHEET_OUTPUT out;
    if( !SCH_IO_KICAD_SEXPR::WriteSheetSnapshot( out, *aRoot.sheet, aSchematic ) || out.bytes.empty() )
        return std::nullopt;
    return std::move( out.bytes );
}

// SCH_COMMIT records the parent symbol for a field change. Check the actual image KiCad
// will own. Its copy constructor rebinds pins; EDA_TEXT's copy can omit a hyperlink.
inline std::unique_ptr<SCH_SYMBOL> UndoImage( SCH_SYMBOL& aSymbol )
{
    auto image = std::make_unique<SCH_SYMBOL>( aSymbol );
    const auto& lib = aSymbol.GetLibSymbolRef();
    const auto& copyLib = image->GetLibSymbolRef();
    if( !lib || !copyLib || lib->GetDrawItems().size() != copyLib->GetDrawItems().size()
        || lib->Compare( *copyLib ) != 0 || aSymbol.m_Uuid != image->m_Uuid
        || aSymbol.GetFields().size() != image->GetFields().size()
        || aSymbol.GetRawPins().size() != 2 || image->GetRawPins().size() != 2 )
        return {};
    for( const auto& item : lib->GetDrawItems() )
    {
        if( item.Type() == SCH_FIELD_T && static_cast<const SCH_FIELD&>( item ).HasHyperlink() )
            return {};
    }
    for( std::size_t i = 0; i < aSymbol.GetFields().size(); ++i )
    {
        const auto& field = aSymbol.GetFields()[i];
        const auto& copy = image->GetFields()[i];
        if( field.m_Uuid != copy.m_Uuid || field.GetId() != copy.GetId() || field.GetOrdinal() != copy.GetOrdinal()
            || field.GetParentGroup() || copy.GetParent() != image.get() || field.GetHyperlink() != copy.GetHyperlink()
            || !field.HasSameContent( copy ) )
            return {};
    }
    for( const wxString& number : { wxString( "1" ), wxString( "2" ) } )
    {
        const auto* pin = aSymbol.GetPin( number );
        const auto* copy = image->GetPin( number );
        if( !pin || !copy || !pin->GetLibPin() || !copy->GetLibPin()
            || pin->m_Uuid != copy->m_Uuid || pin->GetLibPin()->m_Uuid != copy->GetLibPin()->m_Uuid
            || pin->GetParentGroup() || copy->GetParent() != image.get()
            || pin->GetPosition() != copy->GetPosition() || pin->GetOrientation() != copy->GetOrientation()
            || pin->GetNumber() != copy->GetNumber() || pin->GetName() != copy->GetName()
            || pin->GetLength() != copy->GetLength() || pin->GetShape() != copy->GetShape()
            || pin->GetType() != copy->GetType() || pin->GetAlt() != copy->GetAlt() )
            return {};
    }
    return image;
}
} // namespace SCHEMATIC_TRANSACTION_DETAIL

inline std::optional<SELECTION_FACTS> ReadSchematicReference( SCH_EDIT_FRAME& aFrame, wxString& aDocument )
{
    using namespace SCHEMATIC_TRANSACTION_DETAIL;
    try
    {
        const auto root = CurrentRoot( aFrame, aDocument );
        if( !root )
            return std::nullopt;
        const auto target = SelectedTarget( aFrame, *root );
        if( !target )
            return std::nullopt;
        SCHEMATIC_CAPTURE_DETAIL::REFERENCE_GEOMETRY geometry( *target->reference );
        SELECTION_FACTS facts{ aDocument, target->symbol->m_Uuid.AsString(), wxS( "J1 Reference" ),
            wxS( "/" ) + root->sheet->m_Uuid.AsString(), target->reference->GetPosition(),
            geometry.GetBoundingBox(), schIUScale.IU_PER_MM };
        facts.movableSchematicReference = true;
        return facts;
    }
    catch( ... )
    {
        return std::nullopt;
    }
}

inline std::optional<PCB_CAPTURE> CaptureSchematicMove( SCH_EDIT_FRAME& aFrame, const std::string& aRequest )
{
    using namespace SCHEMATIC_TRANSACTION_DETAIL;
    const char* stageError = "The open schematic could not be verified. Reopen the prepared trial project.";
    try
    {
        const auto offset = RequestedOffset( aRequest );
        if( !aRequest.empty() && !offset )
            throw CAPTURE_REFUSAL( "Edit the distance in “Move J1 Reference right by 0.25 mm”. Use 0.0001 to 0.5 mm." );
        wxString document;
        const auto root = CurrentRoot( aFrame, document );
        if( !root )
            throw CAPTURE_REFUSAL( "Open the prepared single-sheet schematic to check this move." );
        stageError = "The saved trial files could not be verified. Reopen an intact prepared project.";
        const auto saved = SavedProject( *root );
        stageError = "KiCad could not read the saved rule settings for comparison.";
        CheckRules( aFrame.Schematic(), saved.project );

        stageError = "KiCad could not capture the current J1 Reference and root sheet.";
        const CAPTURE_CHECKS writer( "KiCad could not capture this complete root sheet with the supported read-only writer." );
        const CAPTURE_CHECKS selection( "Select the visible J1 Reference or its symbol on the prepared root sheet." );
        const auto target = SelectedTarget( aFrame, *root );
        if( aRequest.empty() )
        {
            auto raw = SheetBytes( aFrame.Schematic(), *root );
            writer.Require( bool( raw ), "sheet.read_only_writer" );
            const VECTOR2I anchor = target ? target->reference->GetPosition() : VECTOR2I();
            return PCB_CAPTURE{ { root->Identity(), target ? SYMBOL_ID : "", std::move( *raw ), saved.hashes, {} },
                                target ? "J1" : "", { anchor.x, anchor.y } };
        }
        selection.Require( bool( target ), "selection.target" );
        const VECTOR2I from = target->reference->GetPosition();
        if( from.x != SOURCE_ANCHOR[0] || from.y != SOURCE_ANCHOR[1] )
            throw CAPTURE_REFUSAL( "J1's Reference has already moved. Undo its move or open a fresh example before revising the offset." );
        const VECTOR2I to = from + VECTOR2I( *offset, 0 );
        auto field = CaptureSchematicReferenceMove( aFrame, document, from, to, &SCH_IO_KICAD_SEXPR::WriteSheetSnapshot );
        if( !field )
        {
            // The existing capture rejects both unsupported selections and writer refusals.
            // On failure only, ask the selection-independent writer to identify the failed stage.
            writer.Require( bool( SheetBytes( aFrame.Schematic(), *root ) ), "sheet.read_only_writer" );
            selection.Refuse( "selection.reference_capture" );
        }
        selection.Require( field->screenIdentity == reinterpret_cast<std::uintptr_t>( root->screen ),
                           "selection.screen_identity" );
        const std::string hash = Sha256Hex( field->sheetBytes );
        writer.Require( hash.size() == 64, "sheet.sha256" );
        const std::array<int, 2> origin{ from.x, from.y }, destination{ to.x, to.y };
        nlohmann::json request = {
            { "schema", 2 }, { "instruction", aRequest }, { "project", field->project.ToStdString() },
            { "sheet_uuid", field->sheetUuid.ToStdString() },
            { "sheet_path", field->sheetPath.ToStdString() }, { "symbol_uuid", field->symbolUuid.ToStdString() },
            { "reference", field->reference.ToStdString() }, { "snapshot_sha256", hash },
            { "from_iu", origin }, { "to_iu", destination } };
        wxString operation;
        if( wxGetEnv( wxS( "COPPERPATH_NATIVE_OPERATION" ), &operation )
            && operation == wxS( "schematic.reference.translate" ) )
        {
            request["schema"] = 3;
            request["editor_context"] = {
                { "operation", "schematic.reference.translate" }, { "document", document.ToStdString( wxConvUTF8 ) },
                { "instance", root->Identity() }, { "sheet", request["sheet_path"] }, { "revision_sha256", hash },
                { "saved_sha256", nlohmann::json::parse( saved.hashes ) }, { "target_id", request["symbol_uuid"] },
                { "parent_id", request["sheet_uuid"] }, { "reference", request["reference"] }, { "from_iu", origin }
            };
        }
        return PCB_CAPTURE{ { root->Identity(), SYMBOL_ID, std::move( field->sheetBytes ), saved.hashes, aRequest },
                            "J1", origin, request.dump(), destination };
    }
    catch( const CAPTURE_REFUSAL& )
    {
        throw;
    }
    catch( ... )
    {
        throw CAPTURE_REFUSAL( stageError );
    }
}

// Explicit full-sheet readback, independent of which item is selected or where J1 now sits.
inline std::optional<std::string> ReadSchematicSheet( SCH_EDIT_FRAME& aFrame )
{
    try
    {
        auto state = CaptureSchematicMove( aFrame, {} );
        if( state )
            return std::move( state->revision.live );
    }
    catch( const CAPTURE_REFUSAL& )
    {
        return std::nullopt;
    }
    return std::nullopt;
}

template<class CHANGE, class VERIFY>
inline APPLY_RESULT CommitSchematicField( SCH_EDIT_FRAME& aFrame, SCH_SYMBOL* symbol, SCH_SCREEN* screen,
        std::unique_ptr<SCH_SYMBOL> image, const CHECKED_PCB& aChecked, const wxString& description,
        CHANGE mutate, VERIFY matches )
{
    const int undo = aFrame.GetUndoCommandCount(), redo = aFrame.GetRedoCommandCount();
    bool pushing = false;
    SCH_COMMIT commit( &aFrame );
    commit.Modified( symbol, image.get(), screen );
    if( commit.Empty() )
        return APPLY_RESULT::REFUSED;
    image.release(); // Native commit owns exactly the inspected preimage.
    try
    {
        mutate();
        if( matches( aChecked.after ) )
        {
            pushing = true;
            commit.Push( description );
            const int limit = aFrame.GetMaxUndoItems();
            const int expectedUndo = limit > 0 && undo >= limit ? limit : undo + 1;
            return matches( aChecked.after ) && aFrame.GetUndoCommandCount() == expectedUndo
                   && aFrame.GetRedoCommandCount() == 0 && aFrame.GetUndoActionDescription() == description
                   ? APPLY_RESULT::VERIFIED : APPLY_RESULT::UNCERTAIN;
        }
    }
    catch( ... )
    {
        if( pushing )
            return APPLY_RESULT::UNCERTAIN;
    }
    // A private staged edit has not entered history. Revert using the intact native
    // image and prove recovery from newly resolved live bytes and the original history depth.
    try
    {
        commit.Revert();
        return matches( aChecked.before ) && aFrame.GetUndoCommandCount() == undo
               && aFrame.GetRedoCommandCount() == redo ? APPLY_RESULT::REFUSED : APPLY_RESULT::UNCERTAIN;
    }
    catch( ... )
    {
        return APPLY_RESULT::UNCERTAIN;
    }
}

inline APPLY_RESULT ApplySchematicMove( SCH_EDIT_FRAME& aFrame, const MOVE& aMove,
                                        const PCB_CAPTURE& aCaptured, const CHECKED_PCB& aChecked )
{
    using namespace SCHEMATIC_TRANSACTION_DETAIL;
    const auto offset = RequestedOffset( aCaptured.revision.request );
    if( !offset || aMove.selection != SYMBOL_ID || aMove.from != SOURCE_ANCHOR
        || aMove.from != aCaptured.from || aMove.to != aCaptured.proposedTo
        || aMove.to[0] != SOURCE_ANCHOR[0] + *offset || aMove.to[1] != SOURCE_ANCHOR[1]
        || aChecked.before != aCaptured.revision.live || aChecked.after == aChecked.before
        || aChecked.after.empty() || aChecked.after.size() > FILE_LIMIT )
        return APPLY_RESULT::REFUSED;

    try
    {
        auto fresh = CaptureSchematicMove( aFrame, aCaptured.revision.request );
        if( !fresh || !( fresh->revision == aCaptured.revision ) || fresh->from != aMove.from
            || fresh->proposedTo != aMove.to || fresh->reference != aCaptured.reference
            || fresh->structuredRequest != aCaptured.structuredRequest || fresh->structuredRequest.empty() )
            return APPLY_RESULT::REFUSED;

        wxString document;
        const auto root = CurrentRoot( aFrame, document );
        if( !root || root->Identity() != aCaptured.revision.document )
            return APPLY_RESULT::REFUSED;
        const auto target = SelectedTarget( aFrame, *root );
        if( !target || target->reference->GetPosition() != VECTOR2I( aMove.from[0], aMove.from[1] ) )
            return APPLY_RESULT::REFUSED;
        auto image = UndoImage( *target->symbol );
        if( !image )
            return APPLY_RESULT::REFUSED;

        auto matches = [&]( const std::string& expected ) {
            // Re-resolve the document after the commit's event callbacks. Never use a field
            // pointer after Revert or Undo swaps the parent symbol's field vector.
            auto state = CaptureSchematicMove( aFrame, {} );
            return state && state->revision.document == aCaptured.revision.document
                   && state->revision.saved == aCaptured.revision.saved && state->revision.live == expected;
        };
        return CommitSchematicField( aFrame, target->symbol, root->screen, std::move( image ), aChecked,
                wxS( "Copperpath checked Reference field move" ),
                [&]{ target->reference->SetPosition( VECTOR2I( aMove.to[0], aMove.to[1] ) ); }, matches );
    }
    catch( ... )
    {
        return APPLY_RESULT::REFUSED;
    }
}
} // namespace COPPERPATH_NATIVE
