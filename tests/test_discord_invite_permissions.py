import unittest

from discord_invite_permissions import infer_invite_permissions


class DiscordInvitePermissionTests(unittest.TestCase):
    def test_minimal_bot_gets_only_basic_channel_permissions(self):
        permissions = infer_invite_permissions({"main.py": "import discord\nbot = object()\n"})
        self.assertEqual(permissions, 68608)
        self.assertEqual(permissions & (1 << 3), 0)  # Administrator

    def test_moderation_commands_get_only_the_permissions_they_use(self):
        source = """
import discord
from discord import app_commands

@bot.tree.command()
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction):
    await interaction.channel.purge(limit=10)

@bot.tree.command()
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction, member):
    await member.kick()

@bot.tree.command()
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction, member):
    await member.ban()

await message.add_reaction("✅")
embed = discord.Embed(title="Info")
"""
        permissions = infer_invite_permissions({"main.py": source})
        self.assertEqual(permissions, 93254)
        self.assertEqual(permissions & (1 << 3), 0)  # Administrator

    def test_direct_embed_import_and_alias_get_embed_links(self):
        for source in (
            "from discord import Embed\\nembed = Embed(title='Info')\\n",
            "from discord import Embed as RichEmbed\\nembed = RichEmbed(title='Info')\\n",
        ):
            with self.subTest(source=source):
                permissions = infer_invite_permissions({"main.py": source})
                self.assertEqual(permissions, 68608 + (1 << 14))

    def test_direct_file_import_and_alias_get_attach_files(self):
        for source in (
            "from discord import File\\nfile = File('report.txt')\\n",
            "from discord import File as Upload\\nfile = Upload('report.txt')\\n",
        ):
            with self.subTest(source=source):
                permissions = infer_invite_permissions({"main.py": source})
                self.assertEqual(permissions, 68608 + (1 << 15))

    def test_add_reaction_permission_is_included_when_used(self):
        permissions = infer_invite_permissions({"main.py": "await message.add_reaction('✅')"})
        self.assertEqual(permissions, 68608 + 64)

    def test_thread_and_role_operations_are_detected(self):
        source = """
await channel.create_thread(name="topic")
await member.add_roles(role)
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 28) + (1 << 35) + (1 << 38)
        self.assertEqual(permissions, expected)
        self.assertNotEqual(permissions & (1 << 36), 1 << 36)  # private threads are not substituted

    def test_sending_and_managing_existing_threads_gets_thread_permissions(self):
        source = """
await thread.send("hello")
await thread.edit(archived=True)
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 34) + (1 << 38)
        self.assertEqual(permissions, expected)

    def test_private_thread_creation_uses_private_thread_permission(self):
        source = """
await channel.create_thread(
    name="support",
    type=discord.ChannelType.private_thread,
)
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 36) + (1 << 38)
        self.assertEqual(permissions, expected)
        self.assertEqual(permissions & (1 << 35), 0)

    def test_regular_channel_send_does_not_get_thread_permissions(self):
        permissions = infer_invite_permissions({"main.py": "await channel.send('hello')"})
        self.assertEqual(permissions, 68608)

    def test_unban_operation_gets_ban_members_permission(self):
        permissions = infer_invite_permissions({"main.py": "await guild.unban(user)"})
        self.assertEqual(permissions, 68608 + (1 << 2))

    def test_channel_edit_and_delete_get_manage_channels(self):
        source = """
await channel.edit(topic="updates")
await channel.delete()
"""
        permissions = infer_invite_permissions({"main.py": source})
        self.assertEqual(permissions, 68608 + (1 << 4))

    def test_member_nickname_edit_gets_manage_nicknames(self):
        permissions = infer_invite_permissions(
            {"main.py": 'await member.edit(nick="New nickname")'}
        )
        self.assertEqual(permissions, 68608 + (1 << 27))

    def test_member_role_edit_gets_manage_roles(self):
        permissions = infer_invite_permissions(
            {"main.py": "await member.edit(roles=[role])"}
        )
        self.assertEqual(permissions, 68608 + (1 << 28))

    def test_role_and_guild_edits_get_their_permissions(self):
        source = """
await role.edit(name="Moderator")
await guild.edit(name="Community")
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 28) + (1 << 5)
        self.assertEqual(permissions, expected)

    def test_thread_permissions_are_inferred_when_thread_variable_has_an_unrelated_name(self):
        source = """
async def create_support_thread(channel):
    destination = await channel.create_thread(name="support")
    await destination.send("hello")
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 35) + (1 << 38)
        self.assertEqual(permissions, expected)

    def test_thread_permissions_are_inferred_from_thread_type_annotation(self):
        source = """
async def reply(destination: discord.Thread):
    await destination.send("hello")
"""
        permissions = infer_invite_permissions({"main.py": source})
        expected = 68608 + (1 << 38)
        self.assertEqual(permissions, expected)


    
    def test_manual_guild_permission_checks_are_detected(self):
        source = "if not interaction.user.guild_permissions.manage_messages: pass"
        permissions = infer_invite_permissions({"main.py": source})
        self.assertEqual(permissions, 68608 + 8192)

if __name__ == "__main__":
    unittest.main()
