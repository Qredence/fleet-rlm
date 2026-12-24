"""Call one repository function in a transaction of its own."""


async def call(factory, operation, *args, **options):
    async with factory.begin() as connection:
        return await operation(connection, *args, **options)
